import logging
from datetime import date

from django.utils import timezone as _tzmod
from decimal import Decimal
from django.db import transaction
from django.db.models import F, Q, Sum
from apps.core.utils import round_money
from .models import Account, AccountType, JournalEntry, JournalLine, FixedAsset, DepreciationEntry, FinancialPeriod, AccountMapping

logger = logging.getLogger(__name__)


COA_SEED = [
    ('1001', 'Cash in Hand', AccountType.ASSET),
    ('1002', 'Bank Account', AccountType.ASSET),
    ('1100', 'Accounts Receivable', AccountType.ASSET),
    ('1200', 'Inventory', AccountType.ASSET),
    ('1300', 'Prepaid Expenses', AccountType.ASSET),
    ('1400', 'VAT Receivable (Input VAT)', AccountType.ASSET),   # C3: recoverable input VAT
    ('1500', 'Fixed Assets', AccountType.ASSET),
    ('1510', 'Accumulated Depreciation', AccountType.ASSET),
    ('1600', 'Deferred Tax Asset', AccountType.ASSET),
    ('2001', 'Accounts Payable', AccountType.LIABILITY),
    ('2050', 'Customer Deposits', AccountType.LIABILITY),   # advances/deposits — liability until earned
    ('2800', 'Deferred Tax Liability', AccountType.LIABILITY),
    ('2100', 'VAT Payable', AccountType.LIABILITY),
    ('2200', 'PAYE Payable', AccountType.LIABILITY),
    ('2300', 'Pension Payable', AccountType.LIABILITY),
    ('2400', 'WHT Payable', AccountType.LIABILITY),
    ('2500', 'NSITF Payable', AccountType.LIABILITY),
    ('2600', 'NHF Payable', AccountType.LIABILITY),
    ('2700', 'Accrued Liabilities', AccountType.LIABILITY),
    ('2750', 'ITF Payable', AccountType.LIABILITY),
    ('2850', 'Accrued Leave', AccountType.LIABILITY),
    ('2210', 'Net Salaries Payable', AccountType.LIABILITY),
    ('2910', 'Employee Benefits Payable', AccountType.LIABILITY),
    ('1450', 'Employee Salary Advances', AccountType.ASSET),
    ('3001', 'Owner Equity', AccountType.EQUITY),
    ('3100', 'Retained Earnings', AccountType.EQUITY),
    ('3900', 'Take-On Suspense / Opening Balance Equity', AccountType.EQUITY),
    ('4001', 'Sales Revenue', AccountType.REVENUE),
    ('4100', 'Other Income', AccountType.REVENUE),
    ('4105', 'Salary Advance Fee Income', AccountType.REVENUE),
    ('5001', 'Cost of Goods Sold', AccountType.COST_OF_GOODS),
    ('6001', 'Salaries and Wages', AccountType.EXPENSE),
    ('6100', 'Rent Expense', AccountType.EXPENSE),
    ('6200', 'Utilities', AccountType.EXPENSE),
    ('6300', 'Marketing', AccountType.EXPENSE),
    ('6400', 'Depreciation Expense', AccountType.EXPENSE),
    ('6500', 'Bank Charges', AccountType.EXPENSE),
    ('6600', 'Legal and Professional', AccountType.EXPENSE),
    ('6700', 'Other Expenses', AccountType.EXPENSE),
]


# Roles strict GL mode insists on before a sale, bill, expense or payroll is recorded.
STRICT_GL_REQUIRED_ROLES = (
    'revenue_account', 'cogs_account', 'inventory_account', 'accounts_receivable',
    'cash_account', 'bank_account', 'accounts_payable',
)

# Mapping role -> the account the standard chart (COA_SEED) creates for it.
SEEDED_ROLE_CODES = {
    'revenue_account': '4001', 'cogs_account': '5001', 'inventory_account': '1200',
    'accounts_receivable': '1100', 'cash_account': '1001', 'bank_account': '1002',
    'accounts_payable': '2001', 'vat_output_account': '2100', 'vat_input_account': '1400',
    'paye_account': '2200', 'pension_account': '2300', 'nhf_account': '2600',
    'wht_account': '2400', 'salary_expense_account': '6001',
    'general_expense_account': '6700', 'bank_charges_account': '6500',
}


def missing_strict_gl_roles(mapping):
    """The required roles that have no account (all of them when there is no mapping)."""
    if mapping is None:
        return list(STRICT_GL_REQUIRED_ROLES)
    return [r for r in STRICT_GL_REQUIRED_ROLES if getattr(mapping, f'{r}_id') is None]


def check_strict_gl_mode(organisation):
    """
    Raises ValueError if strict_gl_mode is enabled and any required mapping roles are null.
    Called at the start of business event creation (sale, bill, expense, payroll).

    A business that never got its mapping (older businesses, seeded data) is first
    completed from the standard chart's own accounts. Nothing is guessed: anything
    that cannot be identified that way is still refused, by name.
    """
    if not getattr(organisation, 'strict_gl_mode', False):
        return
    mapping = AccountMapping.objects.filter(organisation=organisation).first()
    if missing_strict_gl_roles(mapping):
        mapping = AccountMappingService.complete_from_seeded_chart(organisation)
    missing = missing_strict_gl_roles(mapping)
    if missing:
        from .serializers import MAPPING_ROLE_LABELS
        names = ', '.join(MAPPING_ROLE_LABELS.get(r, r) for r in missing)
        raise ValueError(
            f"Strict GL mode is on, so this cannot be saved until these accounts are mapped: {names}. "
            "Go to Settings > GL Mapping and choose an account for each."
        )


def safe_post_gl(post_fn, *args, model_instance=None, **kwargs):
    """
    Wraps any post_*_journal call. Updates gl_post_status on the model instance.
    Logs errors and returns (success: bool, error: str|None). The one thing it
    lets through is PeriodLockedError: a locked month or closed year refuses the
    whole operation, so no document is kept that never reached the books.
    """
    from .exceptions import GLAccountNotConfigured, PeriodLockedError
    try:
        post_fn(*args, **kwargs)
        if model_instance and hasattr(model_instance, 'gl_post_status'):
            model_instance.gl_post_status = 'posted'
            model_instance.gl_post_error = ''
            model_instance.save(update_fields=['gl_post_status', 'gl_post_error'])
        return True, None
    except GLAccountNotConfigured as e:
        err = f"GL account not configured: {e.role}"
        logger.warning("safe_post_gl not_configured: %s", err)
        if model_instance and hasattr(model_instance, 'gl_post_status'):
            model_instance.gl_post_status = 'not_configured'
            model_instance.gl_post_error = err
            model_instance.save(update_fields=['gl_post_status', 'gl_post_error'])
        return False, err
    except PeriodLockedError:
        raise
    except Exception as e:
        err = str(e)
        logger.error("safe_post_gl failed: %s", err, exc_info=True)
        if model_instance and hasattr(model_instance, 'gl_post_status'):
            model_instance.gl_post_status = 'failed'
            model_instance.gl_post_error = err
            model_instance.save(update_fields=['gl_post_status', 'gl_post_error'])
        return False, err


class AccountMappingService:
    """Service for managing GL account mappings."""

    # Maps role name → (account_type list, code prefix list, name keywords)
    ROLE_HINTS = {
        'revenue_account':         (['revenue'],          ['4001', '4'],  ['sales', 'revenue', 'income']),
        'shipping_income_account': (['revenue'],          ['4090', '4'],  ['shipping', 'delivery', 'freight', 'carriage']),
        'cogs_account':            (['cogs'],             ['5001', '5'],  ['cost', 'cogs', 'goods']),
        'inventory_account':       (['asset'],            ['1200', '12'], ['inventory', 'stock']),
        'goods_in_transit_account': (['asset'],           ['1250'],       ['goods in transit', 'gr/ir', 'gr ir', 'unbilled receipt', 'clearing']),
        'accounts_receivable':     (['asset'],            ['1100', '11'], ['receivable', 'debtor']),
        'cash_account':            (['asset'],            ['1001', '10'], ['cash']),
        'bank_account':            (['asset'],            ['1002', '10'], ['bank', 'current account']),
        'accounts_payable':        (['liability'],        ['2001', '20'], ['payable', 'creditor', 'payables']),
        'vat_output_account':      (['liability'],        ['2100', '21'], ['vat', 'output vat', 'vat payable']),
        'vat_input_account':       (['asset'],            ['1400'],       ['input vat', 'vat receivable']),
        'paye_account':            (['liability'],        ['2200', '22'], ['paye', 'income tax', 'payroll tax']),
        'pension_account':         (['liability'],        ['2300', '23'], ['pension']),
        'nhf_account':             (['liability'],        ['2600', '26'], ['nhf', 'national housing', 'housing fund']),
        'wht_account':             (['liability'],        ['2400', '24'], ['withholding', 'wht']),
        'salary_expense_account':  (['expense'],          ['6001', '60'], ['salary', 'salaries', 'wages', 'payroll']),
        'general_expense_account': (['expense'],          ['6700', '67'], ['sundry', 'general', 'miscellaneous', 'other expenses']),
        'bank_charges_account':    (['expense'],          ['6500', '65'], ['bank charge', 'bank charges', 'commission', 'fee']),
    }

    # For most roles above, a bare type-match (3 points, the threshold in
    # _find_best_match) is an acceptable auto-guess — those roles are
    # REQUIRED (checked in check_strict_gl_mode), so the system needs SOME
    # account there and a wrong guess is easy to notice and correct via
    # Settings. These two are different: they're optional, off-by-default
    # roles whose whole point is "null means: fall back to existing
    # behaviour, unless a human deliberately opts in". A prefix like '4' or
    # '1' matches nearly every revenue/asset account in any seeded chart of
    # accounts, so a bare type-match auto-fills them to essentially a random
    # account (whichever sorts first) on EVERY new organisation, silently
    # defeating that fallback the moment the org is created — caught only by
    # a test that actually checked account CODES rather than trusting
    # gl_post_status == 'posted'. Requiring an actual keyword hit means these
    # only ever auto-suggest when an account genuinely named for the purpose
    # already exists; otherwise they stay null until someone maps them by hand.
    ROLES_REQUIRING_KEYWORD_MATCH = {'shipping_income_account', 'goods_in_transit_account'}

    @classmethod
    def get_item_class_defaults(cls, organisation) -> dict:
        """
        {product_type: ItemClassGLDefault} for this org, one query. Sits
        between a per-product override and the org-wide AccountMapping
        default — see ItemClassGLDefault's docstring for why.
        """
        from .models import ItemClassGLDefault
        return {
            row.product_type: row
            for row in ItemClassGLDefault.objects.filter(organisation=organisation)
        }

    @classmethod
    def get_or_create_mapping(cls, organisation) -> 'AccountMapping':
        mapping, created = AccountMapping.objects.get_or_create(organisation=organisation)
        if created:
            cls.auto_fill(mapping, organisation)
            # 0.4.3 roles: map to accounts the chart already has (never creates).
            from .foundation_accounts import fill_foundation_roles
            fill_foundation_roles(mapping, organisation)
            mapping.save()
        return mapping

    @classmethod
    def complete_from_seeded_chart(cls, organisation) -> 'AccountMapping | None':
        """Set up a mapping nobody has worked on yet from the standard chart's own accounts.

        A mapping with any role already set is the business's own and is left exactly
        as it is: a role they cleared stays cleared, and strict mode names it.

        An account qualifies when it sits on the standard code with the standard
        type AND is a system account or still carries the standard name. Safe to run
        repeatedly.
        Returns the mapping, or None when there is none and nothing to put in one.
        """
        from .foundation_accounts import FOUNDATION_ACCOUNTS
        wanted = {code: name for code, name, _ in COA_SEED}
        types = {code: kind for code, _, kind in COA_SEED}
        specs = {role: (code, wanted[code], types[code]) for role, code in SEEDED_ROLE_CODES.items()}
        for f in FOUNDATION_ACCOUNTS:
            specs.setdefault(f.role, (f.code, f.name, f.account_type))

        mapping = AccountMapping.objects.filter(organisation=organisation).first()
        if mapping is not None and any(getattr(mapping, f'{r}_id') is not None for r in specs):
            return mapping

        accounts = {
            a.code: a for a in Account.objects.filter(
                organisation=organisation, is_deleted=False, is_active=True,
                children__isnull=True,
            )
        }
        found = {}
        for role, (code, name, kind) in specs.items():
            acct = accounts.get(code)
            if acct is None or acct.account_type != kind:
                continue
            if acct.is_system or acct.name.strip().lower() == name.lower():
                found[role] = acct
        if not found:
            return mapping
        if mapping is None:
            mapping, _ = AccountMapping.objects.get_or_create(organisation=organisation)
        for role, acct in found.items():
            setattr(mapping, role, acct)
        mapping.save()
        return mapping

    @classmethod
    def auto_fill(cls, mapping: 'AccountMapping', organisation) -> None:
        """Best-effort auto-fill using hints. Never raises — just leaves null if nothing found."""
        accounts = list(Account.objects.filter(organisation=organisation, is_deleted=False))
        from .foundation_accounts import claimed_by_foundation, ROLES as FOUNDATION_ROLES
        taken = claimed_by_foundation(accounts)

        def taken_for(role):
            # a role's own foundation account stays a candidate for it (unless the
            # role is deliberately not auto-mapped, see FoundationAccount.map_by_default)
            return claimed_by_foundation(accounts, except_role=role) if role in FOUNDATION_ROLES else taken
        for role, (types, prefixes, keywords) in cls.ROLE_HINTS.items():
            if getattr(mapping, f'{role}_id') is not None:
                continue  # already set, don't overwrite
            require_kw = role in cls.ROLES_REQUIRING_KEYWORD_MATCH
            pool = accounts
            if taken:
                pool = [a for a in accounts if a.id not in taken_for(role)]
            best = cls._find_best_match(pool, types, prefixes, keywords, require_keyword=require_kw)
            if best:
                setattr(mapping, role, best)
        mapping.save()

    @classmethod
    def _find_best_match(cls, accounts, types, prefixes, keywords, require_keyword=False):
        """Score each account: type match (3pts) + code prefix (2pts) + keyword in name (1pt each).

        require_keyword: when True, a bare type/prefix match (which nearly
        every account of that type/prefix gets, in any seeded chart of
        accounts) is not enough to qualify — at least one keyword must
        actually appear in the account name. Use this for optional,
        off-by-default roles where auto-filling a plausible-but-wrong
        account would silently defeat their "null means fall back" design;
        the required roles keep the looser threshold since the system needs
        SOME account there and a merely-plausible guess is easy to correct.
        """
        best, best_score, best_had_keyword = None, 0, False
        for acct in accounts:
            score = 0
            if acct.account_type in types:
                score += 3
            for p in prefixes:
                if acct.code.startswith(p):
                    score += 2
                    break
            name_lower = acct.name.lower()
            had_keyword = any(kw in name_lower for kw in keywords)
            if had_keyword:
                score += sum(1 for kw in keywords if kw in name_lower)
            if score > best_score:
                best, best_score, best_had_keyword = acct, score, had_keyword
        if best_score < 3:
            return None
        if require_keyword and not best_had_keyword:
            return None
        return best

    @classmethod
    def resolve(cls, organisation, role: str) -> 'Account':
        """Return the mapped account for a role. Raises GLAccountNotConfigured if not set."""
        from .exceptions import GLAccountNotConfigured
        mapping = cls.get_or_create_mapping(organisation)
        account = getattr(mapping, role, None)
        if account is None:
            raise GLAccountNotConfigured(role)
        return account

    @classmethod
    def suggest(cls, organisation, role: str) -> 'Account | None':
        """Return the best-guess account without raising. Used for UI suggestions."""
        accounts = list(Account.objects.filter(organisation=organisation, is_deleted=False))
        from .foundation_accounts import claimed_by_foundation, ROLES as FOUNDATION_ROLES
        taken = claimed_by_foundation(accounts, except_role=role if role in FOUNDATION_ROLES else None)
        accounts = [a for a in accounts if a.id not in taken]
        hints = cls.ROLE_HINTS.get(role, ([], [], []))
        require_kw = role in cls.ROLES_REQUIRING_KEYWORD_MATCH
        return cls._find_best_match(accounts, *hints, require_keyword=require_kw)


class AccountingService:
    @staticmethod
    def seed_account_sub_types(organisation):
        """Seed the default account sub-type taxonomy (client COA spec)."""
        from .models import AccountSubType, ACCOUNT_GROUP_SPEC
        for group, (base_type, _statement, sub_names) in ACCOUNT_GROUP_SPEC.items():
            for name in sub_names:
                AccountSubType.objects.get_or_create(
                    organisation=organisation,
                    account_group=group,
                    name=name,
                    defaults={'base_account_type': base_type, 'is_system': True},
                )

    # Control accounts accumulate from sub-ledgers (customers/suppliers/stock/assets)
    # and must not accept direct manual journals — only system auto-posting.
    # 1500/1510 are driven by the fixed-asset register (acquisition / depreciation /
    # disposal services), so they are control-locked too.
    CONTROL_CODES = {'1100', '2001', '1200', '1500', '1510'}  # AR, AP, Inventory, Fixed Assets, Accum. Dep

    @staticmethod
    def seed_chart_of_accounts(organisation):
        from .models import DEFAULT_GROUP_FOR_TYPE, normal_balance_for_type
        AccountingService.seed_account_sub_types(organisation)
        for code, name, acct_type in COA_SEED:
            is_control = code in AccountingService.CONTROL_CODES
            Account.objects.get_or_create(
                organisation=organisation,
                code=code,
                defaults={
                    'name': name,
                    'account_type': acct_type,
                    'account_group': DEFAULT_GROUP_FOR_TYPE.get(acct_type, ''),
                    'normal_balance': normal_balance_for_type(acct_type),
                    'is_control_account': is_control,
                    'allow_posting': not is_control,
                    'is_system': True,
                },
            )
        # 0.4.3 foundation accounts (refunds payable, WHT receivable, GRNI, ...).
        # Accounts only here; the mapping row is filled when it is created, or
        # right now if the organisation already has one.
        from .foundation_accounts import ensure_foundation_accounts
        ensure_foundation_accounts(organisation, create_mapping=False)

    @staticmethod
    def _coerce_date(value):
        """Accept a date or an ISO 'YYYY-MM-DD' string and return a date."""
        from datetime import date as _date
        if isinstance(value, str):
            return _date.fromisoformat(value)
        return value

    @staticmethod
    def get_or_create_suspense_account(organisation):
        """Return the Take-On Suspense / Opening Balance Equity account (3900),
        creating it for legacy orgs that were seeded before it existed."""
        from .models import normal_balance_for_type
        acct = Account.objects.filter(organisation=organisation, code='3900').first()
        if acct:
            return acct
        return Account.objects.create(
            organisation=organisation,
            code='3900',
            name='Take-On Suspense / Opening Balance Equity',
            account_type=AccountType.EQUITY,
            account_group='Equity',
            normal_balance=normal_balance_for_type(AccountType.EQUITY),
            is_system=True,
        )

    @staticmethod
    def _mapped_or_code(organisation, role, code):
        """Resolve a control account via the GL mapping first, falling back to the
        default code. Keeps take-on / opening balances consistent with how business
        events post (so remapping AR/AP/Inventory flows through to take-on too)."""
        try:
            return AccountMappingService.resolve(organisation, role)
        except Exception:
            return AccountingService._get_account_by_code(organisation, code)

    # Which take-on tab owns each control account, for the guard's error message.
    _CONTROL_ACCOUNT_ROUTE = {
        '1100': 'enter these on the Customers tab so each customer balance is recorded individually',
        '2001': 'enter these on the Suppliers tab so each supplier balance is recorded individually',
        '1200': 'enter these on the Inventory tab so each item quantity and cost is recorded individually',
        '1500': 'take these on through the Fixed Assets register',
        '1510': 'take these on through the Fixed Assets register',
    }

    @staticmethod
    def _reverse_prior_entries(entries, actor=None):
        """Reverse prior take-on entries, skipping any that were already reversed.

        The ledger is immutable, so `reverse_journal_entry` leaves the original at
        status='posted'. A take-on re-run therefore re-selects every earlier entry,
        and reversing one twice collides on the reversal's
        (organisation, source_type, source_ref) uniqueness — which surfaced as an
        opaque IntegrityError on the third re-run.
        """
        entries = list(entries)
        if not entries:
            return
        already_reversed = set(
            JournalEntry.objects.filter(
                organisation=entries[0].organisation,
                source_type='reversal',
                source_ref__in=[str(e.id) for e in entries],
            ).values_list('source_ref', flat=True)
        )
        for entry in entries:
            if str(entry.id) in already_reversed:
                continue
            AccountingService.reverse_journal_entry(entry, actor=actor)

    @staticmethod
    def _normalise_side(value, default):
        """Coerce a take-on side to 'debit'/'credit', tolerating 'Dr'/'Cr' and blanks."""
        raw = (str(value or '')).strip().lower()
        if raw in ('debit', 'dr'):
            return 'debit'
        if raw in ('credit', 'cr'):
            return 'credit'
        return default

    @staticmethod
    def _resolve_party_account(organisation, party, fk_attr, role, default_code):
        """Resolve the GL control account for one customer / supplier / product.

        Three tiers: the party's own override, then the org's AccountMapping role,
        then the default code. The per-party tier is what lets a business point an
        individual party at its own receivable/payable/inventory account.
        """
        if party is not None and getattr(party, f'{fk_attr}_id', None):
            return getattr(party, fk_attr)
        return AccountingService._mapped_or_code(organisation, role, default_code)

    @staticmethod
    def _assert_takeon_postable(account):
        """Reject a direct opening balance on a control account.

        AR/AP/Inventory/Fixed-Asset balances accumulate from their sub-ledgers. Posting
        them here as well as on the sub-ledger tabs silently doubles the control account,
        which is the failure this guard exists to prevent. The `code in CONTROL_CODES`
        clause covers legacy orgs seeded before the flags existed (their accounts still
        carry allow_posting=True until the backfill migration runs).
        """
        is_control = (
            not account.allow_posting
            or account.is_control_account
            or account.code in AccountingService.CONTROL_CODES
        )
        if not is_control:
            return
        route = AccountingService._CONTROL_ACCOUNT_ROUTE.get(account.code)
        detail = f", {route}" if route else ""
        raise ValueError(
            f"{account.code} — {account.name} is a control account and cannot take a direct "
            f"opening balance{detail}."
        )

    @staticmethod
    @transaction.atomic
    def set_opening_balances(organisation, as_of_date, entries, created_by=None):
        """
        Post ONE balanced take-on journal for opening balances as of `as_of_date`.

        entries: list of dicts {account: Account, amount: Decimal, side: 'debit'|'credit'}

        Debit-balance accounts are debited, credit-balance accounts credited, and the
        net difference is plugged to Take-On Suspense (3900) so the entry always
        balances — the Sage/QuickBooks take-on pattern. Re-running for the same date
        reverses the prior take-on entries first so corrections are non-destructive.
        """
        AccountingService.assert_period_open(organisation, AccountingService._coerce_date(as_of_date), created_by)
        as_of_date = AccountingService._coerce_date(as_of_date)
        suspense = AccountingService.get_or_create_suspense_account(organisation)

        # Reverse any prior posted opening-balance take-on for this date.
        prior = JournalEntry.objects.filter(
            organisation=organisation,
            source_type='opening_balance',
            source_ref__startswith=f'opening-{as_of_date}',
            status='posted',
        )
        AccountingService._reverse_prior_entries(prior, actor=created_by)

        lines = []
        total_debit = Decimal('0')
        total_credit = Decimal('0')
        for item in entries:
            acct = item['account']
            amount = Decimal(str(item.get('amount') or 0))
            side = (item.get('side') or acct.effective_normal_balance).lower()
            # Checked before the zero-skip so a control account fails loudly rather
            # than being silently ignored when the user leaves the amount blank.
            AccountingService._assert_takeon_postable(acct)
            if amount <= 0:
                continue
            if acct.code == '3900':
                # Never let the user post directly to the suspense plug line.
                continue
            if side == 'debit':
                lines.append((acct, amount, Decimal('0')))
                total_debit += amount
            else:
                lines.append((acct, Decimal('0'), amount))
                total_credit += amount
            acct.opening_balance = amount if side == 'debit' else -amount
            acct.opening_balance_date = as_of_date
            acct.save(update_fields=['opening_balance', 'opening_balance_date'])

        if not lines:
            return None

        # Plug the difference to Take-On Suspense so the take-on always balances.
        diff = total_debit - total_credit
        if diff > Decimal('0'):
            lines.append((suspense, Decimal('0'), diff))
        elif diff < Decimal('0'):
            lines.append((suspense, -diff, Decimal('0')))

        import uuid
        source_ref = f"opening-{as_of_date}-{uuid.uuid4().hex[:12]}"
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Opening balances as of {as_of_date}",
            entry_date=as_of_date,
            lines=lines,
            created_by=created_by,
            ref='OPEN',
            source_type='opening_balance',
            source_ref=source_ref,
        )

    @staticmethod
    @transaction.atomic
    def set_account_opening_balance(organisation, account, amount, side, as_of_date, created_by=None):
        """
        Post an opening balance for a SINGLE account (the account-form 'Option 1' path).

        Reverses only THIS account's prior opening entry (keyed per-account, so it does
        not disturb the batch take-on) and posts DR/CR account + offsetting Take-On
        Suspense so it balances. Passing amount<=0 clears the opening entry.
        """
        AccountingService.assert_period_open(organisation, AccountingService._coerce_date(as_of_date), created_by)
        as_of_date = AccountingService._coerce_date(as_of_date)
        amount = Decimal(str(amount or 0))
        side = (side or account.effective_normal_balance).lower()
        ref_prefix = f"opening-acct-{account.id}"

        # Guard first: a rejected call must not reverse the account's existing entry.
        AccountingService._assert_takeon_postable(account)

        prior = JournalEntry.objects.filter(
            organisation=organisation, source_type='opening_balance',
            source_ref__startswith=ref_prefix, status='posted',
        )
        AccountingService._reverse_prior_entries(prior, actor=created_by)

        account.opening_balance = amount if side == 'debit' else -amount
        account.opening_balance_date = as_of_date
        account.save(update_fields=['opening_balance', 'opening_balance_date'])

        if amount <= 0:
            return None

        suspense = AccountingService.get_or_create_suspense_account(organisation)
        if account.id == suspense.id:
            return None
        if side == 'debit':
            lines = [(account, amount, Decimal('0')), (suspense, Decimal('0'), amount)]
        else:
            lines = [(account, Decimal('0'), amount), (suspense, amount, Decimal('0'))]

        import uuid
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Opening balance — {account.code} {account.name}",
            entry_date=as_of_date,
            lines=lines,
            created_by=created_by,
            ref='OPEN',
            source_type='opening_balance',
            source_ref=f"{ref_prefix}-{uuid.uuid4().hex[:12]}",
        )

    @staticmethod
    @transaction.atomic
    def set_customer_opening_balance(organisation, customer, amount, side, as_of_date, created_by=None):
        """
        Take-on opening balance for a SINGLE customer — the per-customer "Adjust
        Opening Balance" action, as opposed to set_subledger_opening_balances'
        batch wizard. Mirrors set_account_opening_balance's single-party pattern.

        side: 'debit' (customer owes us — the common case) or 'credit' (customer
        is prepaid/in credit). Reverses only THIS customer's prior take-on entry,
        so adjusting one customer never disturbs any other customer, supplier,
        item, or the wizard's own date-scoped take-on.
        """
        AccountingService.assert_period_open(organisation, AccountingService._coerce_date(as_of_date), created_by)
        as_of_date = AccountingService._coerce_date(as_of_date)
        amount = Decimal(str(amount or 0))
        side = AccountingService._normalise_side(side, 'debit')
        ref_prefix = f"opening-customer-{customer.id}"

        prior = JournalEntry.objects.filter(
            organisation=organisation, source_type='opening_balance',
            source_ref__startswith=ref_prefix, status='posted',
        )
        AccountingService._reverse_prior_entries(prior, actor=created_by)

        customer.outstanding_balance = amount if side == 'debit' else -amount
        customer.opening_balance_date = as_of_date
        customer.save(update_fields=['outstanding_balance', 'opening_balance_date', 'updated_at'])

        if amount <= 0:
            return None

        account = AccountingService._resolve_party_account(
            organisation, customer, 'receivable_account', 'accounts_receivable', '1100')
        suspense = AccountingService.get_or_create_suspense_account(organisation)
        if side == 'debit':
            lines = [(account, amount, Decimal('0')), (suspense, Decimal('0'), amount)]
        else:
            lines = [(account, Decimal('0'), amount), (suspense, amount, Decimal('0'))]

        import uuid
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Opening balance — {customer.name}",
            entry_date=as_of_date,
            lines=lines,
            created_by=created_by,
            ref='OPEN',
            source_type='opening_balance',
            source_ref=f"{ref_prefix}-{uuid.uuid4().hex[:12]}",
        )

    @staticmethod
    @transaction.atomic
    def set_supplier_opening_balance(organisation, supplier, amount, side, as_of_date, created_by=None):
        """
        Take-on opening balance for a SINGLE supplier — the per-supplier "Adjust
        Opening Balance" action. Mirrors set_customer_opening_balance above.

        side: 'credit' (we owe them — the common case) or 'debit' (we've prepaid
        an advance). Supplier.opening_balance is positive when we owe them, the
        reverse convention from Customer.outstanding_balance.
        """
        AccountingService.assert_period_open(organisation, AccountingService._coerce_date(as_of_date), created_by)
        as_of_date = AccountingService._coerce_date(as_of_date)
        amount = Decimal(str(amount or 0))
        side = AccountingService._normalise_side(side, 'credit')
        ref_prefix = f"opening-supplier-{supplier.id}"

        prior = JournalEntry.objects.filter(
            organisation=organisation, source_type='opening_balance',
            source_ref__startswith=ref_prefix, status='posted',
        )
        AccountingService._reverse_prior_entries(prior, actor=created_by)

        supplier.opening_balance = amount if side == 'credit' else -amount
        supplier.opening_balance_date = as_of_date
        supplier.save(update_fields=['opening_balance', 'opening_balance_date', 'updated_at'])

        if amount <= 0:
            return None

        account = AccountingService._resolve_party_account(
            organisation, supplier, 'payable_account', 'accounts_payable', '2001')
        suspense = AccountingService.get_or_create_suspense_account(organisation)
        if side == 'credit':
            lines = [(suspense, amount, Decimal('0')), (account, Decimal('0'), amount)]
        else:
            lines = [(account, amount, Decimal('0')), (suspense, Decimal('0'), amount)]

        import uuid
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Opening balance — {supplier.name}",
            entry_date=as_of_date,
            lines=lines,
            created_by=created_by,
            ref='OPEN',
            source_type='opening_balance',
            source_ref=f"{ref_prefix}-{uuid.uuid4().hex[:12]}",
        )

    @staticmethod
    @transaction.atomic
    def set_subledger_opening_balances(organisation, as_of_date, customers=None,
                                       suppliers=None, items=None, created_by=None):
        """
        Take-on opening balances for the sub-ledgers (the wizard's Customers /
        Suppliers / Inventory tabs). Sets each sub-ledger figure AND posts ONE
        balanced take-on journal.

        Each row carries a side, so a customer can be taken on with a credit balance
        (prepayment) and a supplier with a debit balance (advance paid):

            customer debit  -> DR mapped account / CR Take-On Suspense
            customer credit -> DR Take-On Suspense / CR mapped account
            supplier credit -> CR mapped account / DR Take-On Suspense
            supplier debit  -> DR mapped account / CR Take-On Suspense
            item debit      -> DR mapped account / CR Take-On Suspense
            item credit     -> DR Take-On Suspense / CR mapped account

        The GL account is resolved per party (override -> org mapping -> default
        code) and amounts are NETTED per resolved account, so the journal carries
        exactly one line per account no matter how many parties map to it — the
        control account can never be posted twice.

        customers/suppliers: [{id, amount, side?}]
        items: [{product_id, warehouse_id?, quantity, unit_cost?, side?}]
        `side` is optional; it defaults to debit for customers/items and credit for
        suppliers, which reproduces the pre-Dr/Cr behaviour for older callers.

        Re-running for the same date reverses the prior take-on journal and posts
        only the NET stock delta, so a correction never doubles stock or the GL.
        """
        AccountingService.assert_period_open(organisation, AccountingService._coerce_date(as_of_date), created_by)
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse, StockMovement
        from apps.inventory.services import InventoryService

        as_of_date = AccountingService._coerce_date(as_of_date)
        customers = customers or []
        suppliers = suppliers or []
        items = items or []

        ref_prefix = f"opening-subledger-{as_of_date}"
        prior = JournalEntry.objects.filter(
            organisation=organisation, source_type='opening_balance',
            source_ref__startswith=ref_prefix, status='posted',
        )
        AccountingService._reverse_prior_entries(prior, actor=created_by)

        # account_id -> [Account, signed Decimal]; positive == net debit.
        buckets = {}

        def add(account, signed):
            if account is None or signed == 0:
                return
            slot = buckets.setdefault(account.id, [account, Decimal('0')])
            slot[1] += signed

        for c in customers:
            amount = Decimal(str(c.get('amount') or 0))
            if amount == 0:
                continue
            side = AccountingService._normalise_side(c.get('side'), 'debit')
            if amount < 0:  # a negative amount is just the other side
                amount, side = -amount, ('credit' if side == 'debit' else 'debit')
            cust = Customer.objects.filter(
                organisation=organisation, id=c.get('id')
            ).select_related('receivable_account').first()
            if not cust:
                continue
            signed = amount if side == 'debit' else -amount
            cust.outstanding_balance = signed
            cust.save(update_fields=['outstanding_balance', 'updated_at'])
            add(AccountingService._resolve_party_account(
                organisation, cust, 'receivable_account', 'accounts_receivable', '1100'), signed)

        for s in suppliers:
            amount = Decimal(str(s.get('amount') or 0))
            if amount == 0:
                continue
            side = AccountingService._normalise_side(s.get('side'), 'credit')
            if amount < 0:
                amount, side = -amount, ('debit' if side == 'credit' else 'credit')
            sup = Supplier.objects.filter(
                organisation=organisation, id=s.get('id')
            ).select_related('payable_account').first()
            if not sup:
                continue
            # Supplier.opening_balance is positive when we owe them (a credit balance).
            sup.opening_balance = amount if side == 'credit' else -amount
            sup.save(update_fields=['opening_balance', 'updated_at'])
            signed = -amount if side == 'credit' else amount
            add(AccountingService._resolve_party_account(
                organisation, sup, 'payable_account', 'accounts_payable', '2001'), signed)

        # Prior take-on stock, so a re-run posts only the delta instead of stacking.
        prior_stock = {
            (row['product_id'], row['warehouse_id']): row['q']
            for row in StockMovement.objects.filter(
                organisation=organisation, movement_type='opening', reference=ref_prefix,
            ).values('product_id', 'warehouse_id').annotate(q=Sum('quantity'))
        }

        default_wh = Warehouse.objects.filter(organisation=organisation).order_by('created_at').first()
        seen_stock = set()
        for it in items:
            qty = Decimal(str(it.get('quantity') or 0))
            if qty == 0:
                continue
            side = AccountingService._normalise_side(it.get('side'), 'debit')
            if qty < 0:
                qty, side = -qty, ('credit' if side == 'debit' else 'debit')
            product = Product.objects.filter(
                organisation=organisation, id=it.get('product_id')
            ).select_related('inventory_account').first()
            if not product:
                continue
            warehouse = None
            if it.get('warehouse_id'):
                warehouse = Warehouse.objects.filter(organisation=organisation, id=it['warehouse_id']).first()
            warehouse = warehouse or default_wh
            if not warehouse:
                continue
            unit_cost = Decimal(str(it.get('unit_cost') or product.cost_price or 0))
            signed_qty = qty if side == 'debit' else -qty
            key = (product.id, warehouse.id)
            seen_stock.add(key)
            delta = signed_qty - prior_stock.get(key, Decimal('0'))
            if delta != 0:
                AccountingService._move_opening_stock(
                    organisation, product, warehouse, delta, unit_cost,
                    ref_prefix, as_of_date, created_by,
                )
            add(AccountingService._resolve_party_account(
                organisation, product, 'inventory_account', 'inventory_account', '1200'),
                signed_qty * unit_cost)

        # An item dropped from the payload must have its take-on stock backed out,
        # otherwise removing a row silently leaves the stock behind.
        for (product_id, warehouse_id), prior_qty in prior_stock.items():
            if (product_id, warehouse_id) in seen_stock or prior_qty == 0:
                continue
            product = Product.objects.filter(organisation=organisation, id=product_id).first()
            warehouse = Warehouse.objects.filter(organisation=organisation, id=warehouse_id).first()
            if not product or not warehouse:
                continue
            AccountingService._move_opening_stock(
                organisation, product, warehouse, -prior_qty, product.cost_price,
                ref_prefix, as_of_date, created_by,
            )

        if not buckets:
            return None

        lines = []
        net_total = Decimal('0')
        for account, signed in sorted(buckets.values(), key=lambda b: b[0].code):
            if signed == 0:
                continue  # fully-netting parties contribute no line at all
            net_total += signed
            if signed > 0:
                lines.append((account, signed, Decimal('0')))
            else:
                lines.append((account, Decimal('0'), -signed))
        if not lines:
            return None

        suspense = AccountingService.get_or_create_suspense_account(organisation)
        if net_total > 0:
            lines.append((suspense, Decimal('0'), net_total))
        elif net_total < 0:
            lines.append((suspense, -net_total, Decimal('0')))

        import uuid
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Sub-ledger opening balances as of {as_of_date}",
            entry_date=as_of_date,
            lines=lines,
            created_by=created_by,
            ref='OPEN',
            source_type='opening_balance',
            source_ref=f"{ref_prefix}-{uuid.uuid4().hex[:12]}",
        )

    @staticmethod
    def _move_opening_stock(organisation, product, warehouse, delta, unit_cost,
                            ref_prefix, as_of_date, created_by):
        """Post a take-on stock delta, translating the raw stock error into guidance."""
        from apps.inventory.services import InventoryService
        try:
            InventoryService.record_movement(
                organisation=organisation, product=product, warehouse=warehouse,
                quantity=delta, movement_type='opening', unit_cost=unit_cost,
                reference=ref_prefix, notes=f'Opening stock as of {as_of_date}',
                created_by=created_by,
            )
        except ValueError:
            raise ValueError(
                f"{product.sku} — {product.name}: the opening quantity cannot be reduced to this "
                f"level because stock from the original take-on has already been sold or "
                f"transferred. Post a stock adjustment instead."
            )

    @staticmethod
    @transaction.atomic
    def set_item_opening_balance(organisation, product, warehouse, quantity, as_of_date,
                                  unit_cost=None, side=None, created_by=None):
        """
        Take-on opening balance for a SINGLE inventory item at a single warehouse —
        the product-creation and CSV-import path (as opposed to the Beginning
        Balances wizard's batch `set_subledger_opening_balances`, which resyncs
        every item/customer/supplier for a date in one go).

        Reverses only THIS product+warehouse's prior take-on entry (keyed per-item,
        mirroring `set_account_opening_balance`), so creating or re-editing one
        product's opening stock never disturbs any other item, customer, supplier,
        or the wizard's own date-scoped take-on. Posts Debit mapped inventory
        account / Credit Take-On Suspense for a positive balance, reversed for a
        negative one — the same accounting entries the wizard posts.

        Passing quantity<=0 clears the item's opening balance (backs out the stock
        and reverses the journal) without posting a new one.
        """
        AccountingService.assert_period_open(organisation, AccountingService._coerce_date(as_of_date), created_by)
        from apps.inventory.models import StockMovement

        as_of_date = AccountingService._coerce_date(as_of_date)
        quantity = Decimal(str(quantity or 0))
        side = AccountingService._normalise_side(side, 'debit')
        if quantity < 0:
            quantity, side = -quantity, ('credit' if side == 'debit' else 'debit')
        signed_qty = quantity if side == 'debit' else -quantity

        ref_prefix = f"opening-item-{product.id}-{warehouse.id}"

        prior_qty = StockMovement.objects.filter(
            organisation=organisation, movement_type='opening', reference=ref_prefix,
        ).aggregate(q=Sum('quantity'))['q'] or Decimal('0')
        delta = signed_qty - prior_qty

        prior_entries = JournalEntry.objects.filter(
            organisation=organisation, source_type='opening_balance',
            source_ref__startswith=ref_prefix, status='posted',
        )
        AccountingService._reverse_prior_entries(prior_entries, actor=created_by)

        unit_cost = Decimal(str(unit_cost if unit_cost is not None else (product.cost_price or 0)))
        if delta != 0:
            AccountingService._move_opening_stock(
                organisation, product, warehouse, delta, unit_cost,
                ref_prefix, as_of_date, created_by,
            )

        if signed_qty == 0:
            return None

        account = AccountingService._resolve_party_account(
            organisation, product, 'inventory_account', 'inventory_account', '1200')
        amount = abs(signed_qty * unit_cost)
        if amount == 0:
            return None

        suspense = AccountingService.get_or_create_suspense_account(organisation)
        if signed_qty > 0:
            lines = [(account, amount, Decimal('0')), (suspense, Decimal('0'), amount)]
        else:
            lines = [(account, Decimal('0'), amount), (suspense, amount, Decimal('0'))]

        import uuid
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Opening stock — {product.sku} at {warehouse.name} as of {as_of_date}",
            entry_date=as_of_date,
            lines=lines,
            created_by=created_by,
            ref='OPEN',
            source_type='opening_balance',
            source_ref=f"{ref_prefix}-{uuid.uuid4().hex[:12]}",
        )

    @staticmethod
    def _ledger_balance(account, as_of=None):
        """
        Posted-ledger balance for a single account, with the account's normal sign
        applied. This is the SAME source of truth the trial balance uses, optionally
        constrained to entries on/before `as_of`. One aggregate query per account.
        """
        lines = JournalLine.objects.filter(
            journal_entry__organisation=account.organisation,
            account=account,
            journal_entry__status='posted',
        )
        if as_of:
            lines = lines.filter(journal_entry__entry_date__lte=as_of)
        agg = lines.aggregate(d=Sum('debit'), c=Sum('credit'))
        debits = agg['d'] or Decimal('0')
        credits = agg['c'] or Decimal('0')
        if account.account_type in (AccountType.ASSET, AccountType.EXPENSE, AccountType.COST_OF_GOODS):
            return debits - credits
        return credits - debits

    @staticmethod
    def fiscal_year_start(organisation, as_of=None):
        """First day of the fiscal year that contains `as_of` (today when omitted).

        Uses the organisation's FiscalYear record when one covers the date,
        otherwise the calendar year (which is also what close_year closes).
        """
        from datetime import date as _date
        from django.utils import timezone
        from .models import FiscalYear
        as_of = as_of or timezone.localdate()   # business-local (Lagos) date
        fy = FiscalYear.objects.filter(
            organisation=organisation, start_date__lte=as_of, end_date__gte=as_of,
        ).order_by('-start_date').first()
        return fy.start_date if fy else _date(as_of.year, 1, 1)

    @staticmethod
    def account_references(account):
        """Where this account is in use as a default, as plain phrases (empty when nowhere)."""
        from django.db.models import Q as _Q
        from .serializers import MAPPING_ROLES, MAPPING_ROLE_LABELS
        found = []
        mapping = AccountMapping.objects.filter(organisation=account.organisation).first()
        if mapping:
            for role in MAPPING_ROLES:
                if getattr(mapping, f'{role}_id', None) == account.id:
                    found.append(f"the {MAPPING_ROLE_LABELS.get(role, role)} account in GL Mapping")
        from .models import ItemClassGLDefault
        n = ItemClassGLDefault.objects.filter(organisation=account.organisation).filter(
            _Q(inventory_account=account) | _Q(sales_account=account)
            | _Q(cogs_account=account) | _Q(wages_account=account)).count()
        if n:
            found.append(f"an item-class default account ({n})")
        from apps.inventory.models import Product
        n = Product.objects.filter(organisation=account.organisation).filter(
            _Q(inventory_account=account) | _Q(sales_account=account)
            | _Q(cogs_account=account) | _Q(wages_account=account)).count()
        if n:
            found.append(f"the default account on {n} product(s)")
        from apps.expenses.models import ExpenseCategory
        n = ExpenseCategory.objects.filter(organisation=account.organisation, account=account).count()
        if n:
            found.append(f"the account of {n} expense categor{'y' if n == 1 else 'ies'}")
        return found

    @staticmethod
    def account_deactivation_block(account):
        """
        Why this account must not be deactivated, or None when it may be.

        Reports read the ledger by account, so hiding an account that still carries
        a balance would silently unbalance the trial balance and balance sheet. An
        account that new postings are still routed to (GL Mapping, product, item
        class or expense-category default) would also start failing them.
        """
        balance = AccountingService._ledger_balance(account)
        if balance != 0:
            return f"This account still has a balance of {balance:,.2f}. Move it first."
        refs = AccountingService.account_references(account)
        if refs:
            return "This account is still in use as " + "; ".join(refs) + ". Choose another account there first."
        return None

    @staticmethod
    def account_deactivation_warning(account):
        """A caution (not a block) for deactivating an account with postings this fiscal year."""
        from django.utils import timezone
        year_start = AccountingService.fiscal_year_start(account.organisation, timezone.localdate())
        has = JournalLine.objects.filter(
            journal_entry__organisation=account.organisation, account=account,
            journal_entry__status='posted', journal_entry__entry_date__gte=year_start,
        ).exists()
        if has:
            return ("This account had postings this year. It nets to zero, so reports stay correct, "
                    "and its history stays visible, but it can no longer be chosen for new entries.")
        return None

    @staticmethod
    def _ledger_balances(organisation, accounts, as_of=None, prior_end=None):
        """
        Posted-ledger balance of EVERY given account in one grouped query, with each
        account's normal sign applied: {account_id: (balance, prior_balance)}.
        `prior_balance` is the same balance restricted to entries dated on/before
        `prior_end` (zero when prior_end is None). Same source and sign rules as
        _ledger_balance, without one query (or three) per account.
        """
        lines = JournalLine.objects.filter(
            journal_entry__organisation=organisation, journal_entry__status='posted',
        )
        if as_of:
            lines = lines.filter(journal_entry__entry_date__lte=as_of)
        agg = {'d': Sum('debit'), 'c': Sum('credit')}
        if prior_end is not None:
            prior = Q(journal_entry__entry_date__lte=prior_end)
            agg['pd'] = Sum('debit', filter=prior)
            agg['pc'] = Sum('credit', filter=prior)
        totals = {r['account_id']: r for r in lines.values('account_id').annotate(**agg)}
        zero = Decimal('0')
        debit_normal = (AccountType.ASSET, AccountType.EXPENSE, AccountType.COST_OF_GOODS)
        out = {}
        for acct in accounts:
            r = totals.get(acct.id)
            d, c = ((r['d'] or zero), (r['c'] or zero)) if r else (zero, zero)
            pd_, pc_ = ((r.get('pd') or zero), (r.get('pc') or zero)) if r else (zero, zero)
            sign = 1 if acct.account_type in debit_normal else -1
            out[acct.id] = (sign * (d - c), sign * (pd_ - pc_))
        return out

    @staticmethod
    def trial_balance(organisation, as_of=None):
        # Every account, active or not (and even soft-deleted): hiding an account
        # that still carries a balance would unbalance the report. Zero-balance
        # accounts are skipped below, so inactive ones only show when they matter.
        accounts = list(Account.all_objects.filter(organisation=organisation))
        balances = AccountingService._ledger_balances(organisation, accounts, as_of=as_of)
        result = []
        for acct in accounts:
            bal = balances[acct.id][0]
            if bal != 0:
                result.append({
                    'code': acct.code,
                    'name': acct.name,
                    'type': acct.account_type,
                    'balance': bal,
                })
        return result

    @staticmethod
    def balance_sheet(organisation, as_of=None):
        """
        Ledger-derived balance sheet. Every figure is read from the posted general
        ledger — the SAME source as the trial balance — so the sheet is guaranteed to
        balance whenever the trial balance does (a balanced TB mathematically implies
        Assets = Liabilities + Equity + (Revenue − Expenses)).

        P&L net (revenue − expenses − COGS) not yet closed to retained earnings is
        rolled into equity in two computed lines: "Current Year Earnings" (this
        fiscal year, from its start to `as_of`) and "Prior Years Earnings (not yet
        closed)" (everything before the fiscal-year start that close_year has not
        crystallised). Total equity is the same either way; the split just stops
        years of profit being presented as this year's.

        A balance sheet must balance whenever the books are right, so a difference
        here means something is wrong in the ledger. The sheet still adds up (the
        difference is shown on its own line, "Unreconciled difference (needs
        review)", code DIFF, never in the Take-On Suspense account 3900), but it no
        longer hides the problem: `balanced` is False, `ledger_out_of_balance` is
        True and `unreconciled_amount` carries the figure.
        """
        accounts = list(Account.all_objects.filter(organisation=organisation))   # see trial_balance
        assets_data, liabilities_data, equity_data = [], [], []
        total_income = Decimal('0')
        total_expense = Decimal('0')
        prior_income = Decimal('0')     # P&L balances dated before the fiscal-year start
        prior_expense = Decimal('0')
        from datetime import timedelta
        year_start = AccountingService.fiscal_year_start(organisation, as_of)
        prior_end = year_start - timedelta(days=1)
        # One grouped query for every account (current and before-year-start balances).
        balances = AccountingService._ledger_balances(
            organisation, accounts, as_of=as_of, prior_end=prior_end)

        for acct in accounts:
            bal, prior_bal = balances[acct.id]
            row = {'code': acct.code, 'name': acct.name, 'balance': bal}
            if acct.account_type == AccountType.ASSET:
                if acct.code == '1100' and bal < 0:
                    # Customers have paid more than they owe: that is money owed
                    # back to them (IFRS for SMEs: advance received is a
                    # liability), not a negative receivable. Presentation only;
                    # totals still balance.
                    liabilities_data.append({'code': acct.code, 'name': 'Customer credit balances', 'balance': -bal})
                elif bal != 0:
                    assets_data.append(row)
            elif acct.account_type == AccountType.LIABILITY:
                if bal != 0:
                    liabilities_data.append(row)
            elif acct.account_type == AccountType.EQUITY:
                if bal != 0:
                    equity_data.append(row)
            elif acct.account_type == AccountType.REVENUE:
                total_income += bal
                prior_income += prior_bal
            elif acct.account_type in (AccountType.EXPENSE, AccountType.COST_OF_GOODS):
                total_expense += bal
                prior_expense += prior_bal

        # Roll the P&L net into equity (income − expenses), split at the fiscal-year start.
        prior_years_earnings = prior_income - prior_expense
        current_year_earnings = (total_income - total_expense) - prior_years_earnings
        if prior_years_earnings != 0:
            equity_data.append({
                'code': '',
                'name': 'Prior Years Earnings (not yet closed)',
                'balance': prior_years_earnings,
                'is_computed': True,
            })
        if current_year_earnings != 0:
            equity_data.append({
                'code': '',
                'name': 'Current Year Earnings',
                'balance': current_year_earnings,
                'is_computed': True,
            })

        total_assets = sum((r['balance'] for r in assets_data), Decimal('0'))
        total_liabilities = sum((r['balance'] for r in liabilities_data), Decimal('0'))
        total_equity = sum((r['balance'] for r in equity_data), Decimal('0'))

        # With a clean double-entry ledger the difference is 0 by construction.
        # Any residual is shown openly on its own line so the sheet still adds up,
        # but it is never dressed up as a real account and never reported as balanced.
        difference = total_assets - (total_liabilities + total_equity)
        out_of_balance = abs(difference) > Decimal('0.01')
        if out_of_balance:
            equity_data.append({
                'code': 'DIFF',
                'name': 'Unreconciled difference (needs review)',
                'balance': difference,
                'is_computed': True,
                'is_unreconciled': True,
            })
            total_equity += difference

        return {
            'assets': assets_data,
            'liabilities': liabilities_data,
            'equity': equity_data,
            'total_assets': total_assets,
            'total_liabilities': total_liabilities,
            'total_equity': total_equity,
            'current_year_earnings': current_year_earnings,
            'prior_years_earnings': prior_years_earnings,
            'fiscal_year_start': str(year_start),
            # Honest: False whenever the sheet only adds up because of the
            # unreconciled-difference line above.
            'balanced': not out_of_balance,
            'ledger_out_of_balance': out_of_balance,
            'unreconciled_amount': difference if out_of_balance else Decimal('0'),
            # Sales held back from the ledger (cost or inventory account not mapped): they are not in
            # the books at all until the mapping is fixed and they are retried.
            'cogs_missing_invoices': AccountingService.cogs_missing_count(organisation),
            'as_of': str(as_of) if as_of else None,
        }

    @staticmethod
    def _synthetic_account_balances(organisation, as_of=None) -> dict:
        """
        DEPRECATED — no longer used by balance_sheet().

        This reconstructed balances from operational subledgers (SalePayment,
        Expense, StockItem, FixedAsset, Bill …) rather than the posted general
        ledger, which is exactly what caused the Balance Sheet to diverge from the
        Trial Balance (assets from subledgers, no offsetting L+E in the ledger).
        The Balance Sheet is now ledger-derived; do NOT re-wire this as its source.
        Kept only for reference / potential reconciliation tooling.

        Return a dict of {account_code: balance} computed from transaction data.
        """
        balances = {}
        zero = Decimal('0')

        # ── 1001 Cash in Hand ─────────────────────────────────────────────────
        try:
            from apps.sales.models import SalePayment
            sp_qs = SalePayment.objects.filter(organisation=organisation, method='cash')
            if as_of:
                sp_qs = sp_qs.filter(received_at__date__lte=as_of)
            cash_in = sp_qs.aggregate(t=Sum('amount'))['t'] or zero
            from apps.expenses.models import Expense
            exp_qs = Expense.objects.filter(organisation=organisation, is_income=False)
            if as_of:
                exp_qs = exp_qs.filter(expense_date__lte=as_of)
            cash_out = exp_qs.aggregate(t=Sum('amount'))['t'] or zero
            balances['1001'] = max(zero, cash_in - cash_out)
        except Exception:
            pass

        # ── 1002 Bank Account ──────────────────────────────────────────────────
        try:
            from apps.sales.models import SalePayment
            bank_sp_qs = SalePayment.objects.filter(
                organisation=organisation, method__in=['bank_transfer', 'pos']
            )
            if as_of:
                bank_sp_qs = bank_sp_qs.filter(received_at__date__lte=as_of)
            bank_in = bank_sp_qs.aggregate(t=Sum('amount'))['t'] or zero
            from apps.bills.models import BillPayment
            bp_qs = BillPayment.objects.filter(
                organisation=organisation,
                method__in=['bank_transfer', 'cheque', 'pos'],
            )
            if as_of:
                bp_qs = bp_qs.filter(payment_date__lte=as_of)
            bank_out = bp_qs.aggregate(t=Sum('amount'))['t'] or zero
            balances['1002'] = max(zero, bank_in - bank_out)
        except Exception:
            pass

        # ── 1100 Accounts Receivable ──────────────────────────────────────────
        try:
            from apps.customers.models import Customer
            from apps.sales.models import Invoice
            # Credit-sale AR: tracked on Customer.outstanding_balance
            ar = (
                Customer.objects.filter(organisation=organisation)
                .aggregate(t=Sum('outstanding_balance'))['t'] or zero
            )
            # Non-credit invoices with an outstanding balance (e.g. partial cash payments)
            partial_qs = Invoice.objects.filter(
                organisation=organisation,
                status__in=['confirmed', 'partially_paid', 'overdue', 'returned'],
                amount_due__gt=0,
            ).exclude(payment_method='credit')
            if as_of:
                partial_qs = partial_qs.filter(issue_date__lte=as_of)
            partial_ar = partial_qs.aggregate(t=Sum('amount_due'))['t'] or zero
            balances['1100'] = ar + partial_ar
        except Exception:
            pass

        # ── 1200 Inventory ────────────────────────────────────────────────────
        try:
            from apps.inventory.models import StockItem
            items = (
                StockItem.objects
                .filter(organisation=organisation, quantity_on_hand__gt=0)
                .select_related('product')
            )
            inv_value = sum(
                item.quantity_on_hand * item.product.cost_price for item in items
            )
            balances['1200'] = Decimal(str(inv_value))
        except Exception:
            pass

        # ── 1500 Fixed Assets ─────────────────────────────────────────────────
        try:
            fa_qs = FixedAsset.objects.filter(
                organisation=organisation, is_active=True, disposal_date__isnull=True
            )
            if as_of:
                fa_qs = fa_qs.filter(purchase_date__lte=as_of)
            fa_cost = fa_qs.aggregate(t=Sum('purchase_cost'))['t'] or zero
            balances['1500'] = fa_cost
        except Exception:
            pass

        # ── 1510 Accumulated Depreciation (contra-asset — negative) ───────────
        try:
            dep_qs = DepreciationEntry.objects.filter(organisation=organisation)
            if as_of:
                dep_qs = dep_qs.filter(period_year__lt=as_of.year) | DepreciationEntry.objects.filter(
                    organisation=organisation,
                    period_year=as_of.year,
                    period_month__lte=as_of.month,
                )
            acc_dep = dep_qs.aggregate(t=Sum('depreciation_amount'))['t'] or zero
            balances['1510'] = -acc_dep
        except Exception:
            pass

        # ── 2001 Accounts Payable ─────────────────────────────────────────────
        try:
            from apps.bills.models import Bill
            bill_qs = Bill.objects.filter(
                organisation=organisation,
                status__in=['draft', 'received', 'approved', 'partially_paid', 'overdue'],
            )
            if as_of:
                bill_qs = bill_qs.filter(issue_date__lte=as_of)
            ap = bill_qs.aggregate(t=Sum('amount_due'))['t'] or zero
            balances['2001'] = ap
        except Exception:
            pass

        # ── 3100 Retained Earnings (all-time net profit) ──────────────────────
        try:
            from apps.sales.models import Invoice, SaleItem
            from apps.expenses.models import Expense

            inv_qs = Invoice.objects.filter(
                organisation=organisation,
                status__in=['paid', 'confirmed', 'partially_paid', 'credit'],
            )
            if as_of:
                inv_qs = inv_qs.filter(issue_date__lte=as_of)
            revenue = inv_qs.aggregate(t=Sum('total_amount'))['t'] or zero

            cogs = (
                SaleItem.objects.filter(
                    organisation=organisation,
                    invoice__in=inv_qs,
                ).aggregate(t=Sum('cost_of_goods'))['t'] or zero
            )
            re_exp_qs = Expense.objects.filter(organisation=organisation, is_income=False)
            if as_of:
                re_exp_qs = re_exp_qs.filter(expense_date__lte=as_of)
            expenses = re_exp_qs.aggregate(t=Sum('amount'))['t'] or zero
            re_inc_qs = Expense.objects.filter(organisation=organisation, is_income=True)
            if as_of:
                re_inc_qs = re_inc_qs.filter(expense_date__lte=as_of)
            misc_income = re_inc_qs.aggregate(t=Sum('amount'))['t'] or zero
            balances['3100'] = revenue - cogs - expenses + misc_income
        except Exception:
            pass

        return balances

    @staticmethod
    def _period_depreciation(asset, year, month, accumulated_so_far, current_nbv, depreciable_remaining):
        """Depreciation charge for one asset for one period, honouring the asset's
        method and (for the first period) its convention. Returns a Decimal (uncapped;
        the caller clamps to the remaining depreciable base)."""
        import calendar
        zero = Decimal('0')
        method = asset.depreciation_method

        if method == FixedAsset.ZERO:
            return zero
        if method == FixedAsset.IMMEDIATE:
            return depreciable_remaining  # fully written off in the first period
        if method == FixedAsset.UNITS:
            # Units of production needs per-period usage input; the unattended batch
            # run charges nothing (usage-driven posting is handled separately).
            return zero

        # "New month" convention: charge nothing in the purchase month; the first
        # charge lands the following month.
        if (accumulated_so_far <= zero
                and asset.depreciation_convention == FixedAsset.CONV_NEW_MONTH
                and asset.purchase_date.year == year and asset.purchase_date.month == month):
            return zero

        if method == FixedAsset.RB:
            if asset.reducing_balance_rate:
                annual_rate = Decimal(str(asset.reducing_balance_rate)) / Decimal('100')
            elif asset.useful_life_years > 0:
                annual_rate = Decimal('1') / asset.useful_life_years
            else:
                return zero
            monthly = current_nbv * annual_rate / 12
        else:  # straight line
            total_months = asset.useful_life_years * 12
            if total_months <= 0:
                return zero
            monthly = (asset.purchase_cost - asset.residual_value) / total_months

        # Pro-rata the first period (partial month of purchase) when configured.
        if accumulated_so_far <= zero and asset.depreciation_convention == FixedAsset.CONV_PRORATA:
            pd = asset.purchase_date
            if pd.year == year and pd.month == month:
                days_in_month = calendar.monthrange(year, month)[1]
                active_days = days_in_month - pd.day + 1
                if 0 < active_days < days_in_month:
                    monthly = monthly * Decimal(active_days) / Decimal(days_in_month)
        # To the kobo. Reducing balance (and any straight line that does not
        # divide evenly) produced charges like 16,666.6667 that were posted as
        # is, so the ledger carried fractions of a kobo (302,379.327 on staging)
        # and drifted from the register. The caller's clamp to the remaining
        # depreciable base still makes the final period land exactly.
        from decimal import ROUND_HALF_UP
        return monthly.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @staticmethod
    def run_depreciation_catch_up(organisation, up_to_year, up_to_month, created_by=None, draft=False):
        """Run depreciation for every month from the earliest asset's start up to the
        target period (the reviewer's 'yearly / through the life span' ask). Returns
        the combined list of entries created across all periods."""
        from datetime import date as _date
        assets = (
            FixedAsset.objects
            .filter(organisation=organisation, is_active=True, disposal_date__isnull=True)
            .exclude(category=FixedAsset.LAND)
        )
        starts = [a.purchase_date for a in assets]
        if not starts:
            return []
        start = min(starts)
        target = _date(up_to_year, up_to_month, 1)
        all_entries = []
        y, mo = start.year, start.month
        while _date(y, mo, 1) <= target:
            all_entries.extend(
                AccountingService.run_depreciation(organisation, y, mo, created_by=created_by, draft=draft)
            )
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        return all_entries

    @staticmethod
    @transaction.atomic
    def run_depreciation(organisation, year, month, created_by=None, draft=False):
        from .exceptions import PeriodLockedError
        import calendar
        from datetime import date as _date

        period_last_day = _date(year, month, calendar.monthrange(year, month)[1])
        assets = (
            FixedAsset.objects
            .filter(
                organisation=organisation,
                is_active=True,
                disposal_date__isnull=True,
                purchase_date__lte=period_last_day,
            )
            .exclude(category=FixedAsset.LAND)
            .prefetch_related('depreciation_entries')
        )
        entries = []
        for asset in assets:
            if any(
                e.period_year == year and e.period_month == month
                for e in asset.depreciation_entries.all()
            ):
                continue

            accumulated_so_far = sum(
                e.depreciation_amount for e in asset.depreciation_entries.all()
            ) or Decimal('0')
            current_nbv = asset.purchase_cost - accumulated_so_far
            depreciable_remaining = current_nbv - asset.residual_value

            if depreciable_remaining <= Decimal('0'):
                continue

            monthly_dep = AccountingService._period_depreciation(
                asset, year, month, accumulated_so_far, current_nbv, depreciable_remaining
            )
            monthly_dep = min(monthly_dep, depreciable_remaining)
            monthly_dep = max(Decimal('0'), monthly_dep)
            if monthly_dep <= 0:
                # 0% method, units with no usage, or nothing left to charge.
                continue

            accumulated = accumulated_so_far + monthly_dep
            nbv = max(asset.residual_value, asset.purchase_cost - accumulated)

            # refuse before the schedule row exists: it would never reach the books
            AccountingService.assert_period_open(
                organisation, period_last_day, created_by, source='depreciation')

            entry = DepreciationEntry.objects.create(
                organisation=organisation,
                asset=asset,
                period_year=year,
                period_month=month,
                depreciation_amount=monthly_dep,
                accumulated_to_date=accumulated,
                net_book_value=nbv,
            )
            # Post depreciation to the GL so it flows onto the ledger-derived P&L and
            # Balance Sheet: DR Depreciation Expense (6400) / CR Accumulated
            # Depreciation (1510). Non-fatal — a missing GL account never blocks the
            # depreciation run itself.
            try:
                AccountingService.post_depreciation_journal(
                    organisation, asset, monthly_dep, period_last_day, created_by=created_by, draft=draft
                )
            except PeriodLockedError:
                raise
            except Exception:
                logger.warning(
                    "Depreciation GL post skipped for asset %s %s-%s",
                    getattr(asset, 'asset_code', asset.pk), year, month,
                    exc_info=True,
                )
            entries.append(entry)
        return entries

    @staticmethod
    def _get_account_by_code(organisation, code):
        """Return the org's Account for a GL code, or None. Used for code-mapped roles
        (fixed assets / accumulated depreciation / depreciation expense) that have no
        AccountMapping role."""
        return Account.objects.filter(organisation=organisation, code=code).first()

    @staticmethod
    def post_depreciation_journal(organisation, asset, amount, entry_date, created_by=None, draft=False):
        """DR Depreciation Expense / CR Accumulated Depreciation. Uses the asset type's
        mapped accounts when set, else the defaults (6400 / 1510). When draft=True the
        journal is created as a DRAFT (pending approval) rather than posted, so an
        accountant can review the batch before it hits the ledger."""
        amount = Decimal(str(amount or 0))
        if amount <= 0:
            return None
        at = getattr(asset, 'asset_type', None)
        dep_exp = (at.depreciation_expense_account if at and at.depreciation_expense_account_id else None) \
            or AccountingService._get_account_by_code(organisation, '6400')
        acc_dep = (at.accumulated_depreciation_account if at and at.accumulated_depreciation_account_id else None) \
            or AccountingService._get_account_by_code(organisation, '1510')
        if not dep_exp or not acc_dep:
            return None
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Depreciation — {getattr(asset, 'name', '')}".strip(' —'),
            entry_date=entry_date,
            lines=[(dep_exp, amount, Decimal('0')), (acc_dep, Decimal('0'), amount)],
            created_by=created_by,
            ref='DEP',
            source_type='depreciation',
            source_ref=f"{asset.pk}-{entry_date.year}-{entry_date.month}",
            status='draft' if draft else 'posted',
            approval_status='pending' if draft else 'none',
        )

    @staticmethod
    @transaction.atomic
    def record_usage_depreciation(organisation, asset, year, month, units, created_by=None):
        """Units-of-Production depreciation for one period: charge =
        units × (cost − residual) / total_units, capped at the remaining depreciable
        base. Creates the depreciation entry (with the units) and posts it to the GL.
        Idempotent per (asset, year, month)."""
        import calendar
        from datetime import date as _date
        from .models import DepreciationEntry
        units = Decimal(str(units or 0))
        total = Decimal(str(asset.total_units or 0))
        if units <= 0 or total <= 0:
            raise ValueError("Units of Usage needs a positive usage and a total-units figure on the asset.")
        if DepreciationEntry.objects.filter(asset=asset, period_year=year, period_month=month).exists():
            raise ValueError(f"Depreciation for {year}-{month:02d} already exists for this asset.")

        accumulated_so_far = Decimal(str(asset.accumulated_depreciation or 0))
        depreciable_remaining = Decimal(str(asset.purchase_cost)) - accumulated_so_far - Decimal(str(asset.residual_value or 0))
        if depreciable_remaining <= 0:
            raise ValueError("This asset is already fully depreciated.")

        charge = (units * (Decimal(str(asset.purchase_cost)) - Decimal(str(asset.residual_value or 0))) / total)
        charge = min(charge.quantize(Decimal('0.01')), depreciable_remaining)
        accumulated = accumulated_so_far + charge
        nbv = max(Decimal(str(asset.residual_value or 0)), Decimal(str(asset.purchase_cost)) - accumulated)
        period_last_day = _date(year, month, calendar.monthrange(year, month)[1])

        entry = DepreciationEntry.objects.create(
            organisation=organisation, asset=asset, period_year=year, period_month=month,
            depreciation_amount=charge, accumulated_to_date=accumulated, net_book_value=nbv, units=units,
        )
        AccountingService.post_depreciation_journal(
            organisation, asset, charge, period_last_day, created_by=created_by
        )
        return entry

    @staticmethod
    @transaction.atomic
    def post_depreciation_drafts(organisation, year, month, user=None):
        """Post (approve) all DRAFT depreciation journals for a period — the 'Post
        Batch' step of the semi-automated depreciation run."""
        import calendar
        from datetime import date as _date
        last_day = _date(year, month, calendar.monthrange(year, month)[1])
        drafts = JournalEntry.objects.filter(
            organisation=organisation, source_type='depreciation', status='draft',
            entry_date=last_day,
        )
        count = 0
        if drafts:
            AccountingService.assert_period_open(organisation, last_day, user, source='depreciation')
        for je in drafts:
            je.status = 'posted'
            je.approval_status = 'approved'
            je.posted_by = user
            je.approved_by = user
            je.save(update_fields=['status', 'approval_status', 'posted_by', 'approved_by'])
            count += 1
        return count

    # ──────────────────────────────────────────────────────────────────────────
    # Auto-posting helpers
    # ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _has_active_grant(period, user) -> bool:
        """True if `user` holds an active (non-revoked, unexpired) posting grant for
        `period` — a time-boxed exception to post into a locked period."""
        from django.utils import timezone as _tz
        from .models import PeriodPostingGrant
        if user is None or not getattr(user, 'id', None):
            return False
        return PeriodPostingGrant.objects.filter(
            period=period, user=user, revoked=False, expires_at__gt=_tz.now(),
        ).exists()

    @staticmethod
    def is_period_locked(organisation, date, user=None) -> bool:
        """Return True if the financial period for date is locked.

        If `user` is given and holds an active posting grant for that period, it is
        treated as unlocked for them (time-boxed administrator exception).
        """
        try:
            locked = FinancialPeriod.objects.filter(
                organisation=organisation,
                year=date.year,
                month=date.month,
                is_locked=True,
            ).first()
            if not locked:
                return False
            if user is not None and AccountingService._has_active_grant(locked, user):
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _last_weekday_of_month(year, month, weekday):
        """Return the date of the last given weekday (0=Mon..6=Sun) in the month."""
        import calendar
        from datetime import date as _date, timedelta
        last_dom = calendar.monthrange(year, month)[1]
        d = _date(year, month, last_dom)
        return d - timedelta(days=(d.weekday() - weekday) % 7)

    @staticmethod
    @transaction.atomic
    def generate_fiscal_year(organisation, year, start_date, rule='last_day_of_month',
                             closing_day=None, weekday=None, created_by=None):
        """Generate a FiscalYear + its 12 monthly FinancialPeriods (the 'Generate
        Accounting Periods' wizard). Idempotent: returns the existing FiscalYear if
        one already exists for `year`. Existing periods are linked/updated, never
        duplicated, so locks are preserved.
        """
        import calendar
        from datetime import date as _date
        from .models import FiscalYear, FinancialPeriod

        start_date = AccountingService._coerce_date(start_date)
        existing = FiscalYear.objects.filter(organisation=organisation, year=int(year)).first()
        if existing:
            return existing

        periods = []
        cur_year, cur_month = start_date.year, start_date.month
        for i in range(12):
            p_start = start_date if i == 0 else _date(cur_year, cur_month, 1)
            last_dom = calendar.monthrange(cur_year, cur_month)[1]
            if rule == 'specific_day' and closing_day:
                p_end = _date(cur_year, cur_month, min(int(closing_day), last_dom))
            elif rule == 'last_weekday' and weekday is not None:
                p_end = AccountingService._last_weekday_of_month(cur_year, cur_month, int(weekday))
            else:
                p_end = _date(cur_year, cur_month, last_dom)
            periods.append((cur_year, cur_month, i + 1, p_start, p_end))
            cur_month += 1
            if cur_month > 12:
                cur_month, cur_year = 1, cur_year + 1

        fy = FiscalYear.objects.create(
            organisation=organisation, year=int(year), start_date=start_date,
            end_date=periods[-1][4], generation_rule=rule,
        )
        for (py, pm, pn, ps, pe) in periods:
            FinancialPeriod.objects.update_or_create(
                organisation=organisation, year=py, month=pm,
                defaults={'fiscal_year': fy, 'period_number': pn, 'start_date': ps, 'end_date': pe},
            )
        return fy

    @staticmethod
    def grant_period_access(organisation, period, user, granted_by=None, days=3,
                            expires_at=None, reason=''):
        """Grant a user a time-boxed exception to post into a locked period."""
        from django.utils import timezone as _tz
        from datetime import timedelta
        from .models import PeriodPostingGrant
        if expires_at is None:
            expires_at = _tz.now() + timedelta(days=int(days or 3))
        grant = PeriodPostingGrant.objects.create(
            organisation=organisation, period=period, user=user,
            granted_by=granted_by, expires_at=expires_at, reason=reason,
        )
        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.UPDATE, user=granted_by, organisation=organisation,
                model_name='PeriodPostingGrant', object_id=str(grant.id), object_repr=str(grant),
                changes={'event': 'period_grant_created', 'user': str(user.id),
                         'period': str(period.id), 'expires_at': str(expires_at), 'reason': reason},
                is_owner_action=True,
            )
        except Exception:
            pass
        return grant

    @staticmethod
    def assert_period_open(organisation, entry_date, user, ref='', source=''):
        """
        Refuse posting into a locked period unless `user` holds an active
        posting grant for it (which is then audit-logged). Shared by automatic
        posting (post_journal_entry) and the manual journal Post/Approve
        actions, which used to flip a draft to posted without checking.
        """
        from .exceptions import PeriodLockedError

        if not entry_date:
            return
        locked_period = FinancialPeriod.objects.filter(
            organisation=organisation,
            year=entry_date.year,
            month=entry_date.month,
            is_locked=True,
        ).first()
        if not locked_period:
            return
        if AccountingService._has_active_grant(locked_period, user):
            # Posted into a locked period under an administrator grant — record it.
            try:
                from apps.core.models import AuditLog
                AuditLog.log(
                    action=AuditLog.UPDATE, user=user, organisation=organisation,
                    model_name='FinancialPeriod', object_id=str(locked_period.id),
                    object_repr=str(locked_period),
                    changes={'event': 'locked_period_post_via_grant', 'ref': ref, 'source': source},
                )
            except Exception:
                pass
            return
        raise PeriodLockedError(AccountingService.period_lock_message(locked_period))

    @staticmethod
    def _closed_message(period):
        fy = period.fiscal_year if period.fiscal_year_id else None
        if fy is None or not fy.is_closed:
            return None
        return f"{fy.year} is closed. Date it in the open year, or ask the owner to reopen the period."

    @staticmethod
    def period_lock_message(period) -> str:
        return (AccountingService._closed_message(period)
                or f"Period {period} is locked. Unlock it before posting.")

    @staticmethod
    def closed_year_message(organisation, on):
        """The closed-year wording for a date, or None if its year is not closed."""
        on = AccountingService._coerce_date(on)
        period = FinancialPeriod.objects.filter(
            organisation=organisation, year=on.year, month=on.month, is_locked=True,
        ).first()
        return AccountingService._closed_message(period) if period else None

    @staticmethod
    def validate_manual_lines(amounts):
        """
        Rules for a hand-entered journal, given (debit, credit) per line.

        The old check let debits and credits differ by up to 0.01 and said
        nothing about signs, so a journal 1 kobo out, one with negative
        amounts, one with a debit and a credit on the same line, and an
        all-zero one were all accepted and posted; the first left the trial
        balance out by 0.01.
        """
        cent = Decimal('0.01')
        total_debit = total_credit = Decimal('0')
        for debit, credit in amounts:
            debit, credit = Decimal(str(debit or 0)), Decimal(str(credit or 0))
            if debit < 0 or credit < 0:
                raise ValueError('Amounts cannot be negative. Put the amount in the other column instead.')
            if debit > 0 and credit > 0:
                raise ValueError('A line can carry a debit or a credit, not both.')
            total_debit += debit
            total_credit += credit
        if total_debit.quantize(cent) != total_credit.quantize(cent):
            raise ValueError(f'Journal entry not balanced: debits={total_debit}, credits={total_credit}')
        if total_debit == 0:
            raise ValueError('Journal entry has no amounts.')

    @staticmethod
    def post_journal_entry(
        organisation,
        description: str,
        entry_date,
        lines: list,  # list of (Account_object, debit: Decimal, credit: Decimal)
        created_by=None,
        ref: str = 'AUTO',
        source_type: str = '',
        source_ref: str = '',
        status: str = 'posted',
        approval_status: str = 'none',
    ) -> 'JournalEntry':
        """
        Create a balanced double-entry journal entry.

        lines: list of (Account_object, debit: Decimal, credit: Decimal)

        Idempotent: if source_type+source_ref already exists for this org, returns
        the existing JournalEntry without creating a duplicate.

        Raises PeriodLockedError if the entry_date falls in a locked period.
        """
        AccountingService.assert_period_open(
            organisation, entry_date, created_by, ref=ref, source=f'{source_type}/{source_ref}',
        )

        # Idempotency: return existing entry if same source already posted
        if source_type and source_ref:
            existing = JournalEntry.objects.filter(
                organisation=organisation,
                source_type=source_type,
                source_ref=source_ref,
            ).first()
            if existing:
                return existing

        # Filter out zero lines, rounding each amount to 2dp first so what gets
        # balance-checked is exactly what gets posted (upstream float arithmetic
        # can carry noise past 2dp, e.g. 100.004999999999).
        non_zero_lines = [
            (acct, round_money(Decimal(str(d))), round_money(Decimal(str(c))))
            for (acct, d, c) in lines if d > 0 or c > 0
        ]
        if not non_zero_lines:
            logger.warning("post_journal_entry: all lines are zero, skipping. ref=%s", ref)
            return None

        # E2: validate debits == credits before committing (raise, don't silently post).
        # Exact equality, not a tolerance band: a 1-kobo-out entry is a real bug in
        # the caller, not rounding noise, once each line is already rounded above.
        total_debits  = sum(d for _, d, _ in non_zero_lines)
        total_credits = sum(c for _, _, c in non_zero_lines)
        if total_debits != total_credits:
            raise ValueError(
                f"Journal entry imbalanced: debits={total_debits}, credits={total_credits} "
                f"(ref={ref}, source={source_type}/{source_ref})"
            )

        with transaction.atomic():
            entry = JournalEntry.objects.create(
                organisation=organisation,
                description=description,
                entry_date=entry_date,
                reference='',  # will be auto-set in save()
                status=status,
                approval_status=approval_status,
                created_by=created_by,
                source_type=source_type,
                source_ref=source_ref,
            )
            for account, debit, credit in non_zero_lines:
                JournalLine.objects.create(
                    journal_entry=entry,
                    account=account,
                    debit=debit,
                    credit=credit,
                )

        # Emit audit log
        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.CREATE,
                user=created_by,
                organisation=organisation,
                model_name='JournalEntry',
                object_id=str(entry.id),
                object_repr=str(entry),
                changes={
                    'reference': entry.reference,
                    'description': description,
                    'entry_date': str(entry_date),
                    'source_type': source_type,
                    'source_ref': source_ref,
                    'auto_posted': True,
                },
            )
        except Exception:
            pass  # Audit log is non-fatal

        return entry

    @staticmethod
    @transaction.atomic
    def reverse_journal_entry(journal_entry: 'JournalEntry', actor=None, entry_date=None) -> 'JournalEntry':
        """
        Create a reversing JournalEntry that mirrors `journal_entry`'s lines with
        debit/credit swapped, netting every account back to its pre-entry balance
        WITHOUT modifying or deleting the original entry/lines (immutable ledger).

        entry_date: the date of the reversal; today when omitted. Pass the original
        entry's date to take an entry out of the month it was booked in.
        The period of the reversal date must be open (PeriodLockedError otherwise,
        unless `actor` holds an administrator grant for it).

        Idempotent: an entry that has already been reversed returns its existing
        reversal instead of creating (or colliding with) a second one.

        Returns the reversing JournalEntry.
        """
        from django.utils import timezone as _tz

        existing = JournalEntry.objects.filter(
            organisation=journal_entry.organisation, source_type='reversal',
            source_ref=str(journal_entry.id),
        ).first()
        if existing:
            return existing

        original_lines = list(journal_entry.lines.all())
        if not original_lines:
            raise ValueError(f"Journal entry {journal_entry.reference} has no lines to reverse.")

        entry_date = entry_date or _tz.localdate()   # business-local (Lagos) date
        AccountingService.assert_period_open(
            journal_entry.organisation, entry_date, actor,
            ref=journal_entry.reference, source=f'reversal/{journal_entry.id}',
        )

        reversing_entry = JournalEntry.objects.create(
            organisation=journal_entry.organisation,
            description=f"Reversal of {journal_entry.reference}: {journal_entry.description}",
            # today (business-local) unless the caller says otherwise
            entry_date=entry_date,
            reference='',  # auto-assigned in save()
            status='posted',
            created_by=actor,
            source_type='reversal',
            source_ref=str(journal_entry.id),
        )
        for line in original_lines:
            JournalLine.objects.create(
                journal_entry=reversing_entry,
                account=line.account,
                debit=line.credit,   # swapped
                credit=line.debit,   # swapped
                description=f"Reversal: {line.description}" if line.description else "Reversal",
            )

        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.CREATE,
                user=actor,
                organisation=journal_entry.organisation,
                model_name='JournalEntry',
                object_id=str(reversing_entry.id),
                object_repr=str(reversing_entry),
                changes={
                    'reference': reversing_entry.reference,
                    'reverses': journal_entry.reference,
                    'reverses_id': str(journal_entry.id),
                },
            )
        except Exception:
            pass  # Audit log is non-fatal

        return reversing_entry

    @staticmethod
    def post_sale_journal(organisation, invoice, user=None):
        """Post (or re-post, idempotently) an invoice's sale entry. The posting
        rules live in apps.sales.ledger; this is the retained entry point for the
        GL-retry path. Raises on failure."""
        from django.utils import timezone as _tz
        from apps.sales import ledger
        if invoice.status == 'voided':
            raise ValueError("This invoice is voided; a voided invoice is never posted to the ledger.")
        if invoice.is_deferred and invoice.fulfilled_at is None:
            mode, entry_date = 'deferred', invoice.issue_date
        elif invoice.is_deferred and ledger.is_new_style_deferred(invoice):
            mode, entry_date = 'fulfilment', _tz.localtime(invoice.fulfilled_at).date()
        elif invoice.is_deferred:
            mode, entry_date = 'full', _tz.localtime(invoice.fulfilled_at).date()   # the Lagos delivery day
        else:
            mode, entry_date = 'full', invoice.issue_date
        return ledger.post_sale_entry(organisation, invoice, user, mode=mode, entry_date=entry_date)

    @staticmethod
    def sale_cogs_posted(organisation, invoice) -> bool:
        """True when this invoice's cost of sales is in the ledger (own journal, or
        inside the sale entry, which is where the 0.4.0 sales ledger books it; an
        edited invoice's re-posted entry has source_ref '<id>:rN', hence startswith)."""
        if JournalEntry.objects.filter(
                organisation=organisation, source_type='sale_cogs', source_ref=str(invoice.id)).exists():
            return True
        return JournalLine.objects.filter(
            journal_entry__organisation=organisation, journal_entry__source_type='sale',
            journal_entry__source_ref__startswith=str(invoice.id), journal_entry__status='posted',
            account__account_type=AccountType.COST_OF_GOODS,
        ).exists()

    @staticmethod
    def cogs_missing_count(organisation) -> int:
        """Sales held back from the ledger because the cogs or inventory account is not
        mapped (the whole sale entry is withheld, 0.4.0): they are in neither the Profit & Loss
        nor the Balance Sheet until the mapping is fixed and the sale is retried."""
        from apps.sales.models import Invoice
        return Invoice.objects.filter(
            organisation=organisation, gl_post_status__in=('not_configured', 'failed'),
        ).filter(
            Q(gl_post_error__contains='cogs_account') | Q(gl_post_error__contains='inventory_account')
        ).count()

    @staticmethod
    def missing_sale_mappings(organisation, needs_cogs=True):
        """Roles a confirmed sale needs that are not mapped (does not raise, does not auto-fill)."""
        mapping = AccountMapping.objects.filter(organisation=organisation).first()
        roles = ['revenue_account'] + (['cogs_account', 'inventory_account'] if needs_cogs else [])
        return [r for r in roles if mapping is None or getattr(mapping, f'{r}_id') is None]

    @staticmethod
    def tender_asset_account(organisation, method: str):
        """Which asset account a tender lands in.

        Cash goes to the drawer; card, transfer and terminal payments go to the
        bank. Getting this wrong makes the end-of-day cash count irreconcilable
        with the ledger, so every payment path resolves it here rather than
        deciding for itself.
        """
        if method == 'cash':
            return AccountMappingService.resolve(organisation, 'cash_account')
        # a cheque is banked, not kept in the drawer
        if method in ('bank_transfer', 'pos', 'card', 'transfer', 'cheque'):
            return AccountMappingService.resolve(organisation, 'bank_account')
        return AccountMappingService.resolve(organisation, 'cash_account')

    @staticmethod
    def post_gateway_payment_journal(organisation, invoice, payment, provider=""):
        """DR Bank/Cash → CR Accounts Receivable for a provider-confirmed payment.

        Used when an invoice was raised before the money arrived (a storefront
        order, or a payment link sent after the fact), so the sale already sits
        in receivables and this entry clears it.
        """
        from django.utils import timezone
        zero = Decimal('0')
        amt = Decimal(str(payment.amount))
        asset = AccountingService.tender_asset_account(organisation, payment.method)
        ar_acct = AccountingService._resolve_party_account(
            organisation, invoice.customer, 'receivable_account', 'accounts_receivable', '1100')
        label = f" ({provider})" if provider else ""
        return AccountingService.post_journal_entry(
            organisation,
            description=f"Payment received – {invoice.invoice_number}{label}",
            entry_date=timezone.localdate(),
            lines=[(asset, amt, zero), (ar_acct, zero, amt)],
            created_by=None,
            ref=invoice.invoice_number,
            source_type='gateway_payment',
            source_ref=str(payment.id),
        )

    @staticmethod
    def post_credit_payment_journal(organisation, customer, amount: Decimal, user=None, description="", date=None, invoice=None, method="cash", source_ref=None):
        """DR Cash/Bank → CR Accounts Receivable when a credit customer pays.

        `source_ref` must identify THIS payment. post_journal_entry skips any
        entry whose source_type+source_ref already exists, so a key shared by
        several payments (the customer, or an invoice paid in instalments)
        posts the first one and silently drops every later one — the invoice
        reads "paid" while Cash and AR never move. Callers pass the payment
        record's id; without one, each call gets a fresh key.
        """
        from django.utils import timezone
        zero = Decimal('0')
        amt = Decimal(str(amount))

        asset_acct = AccountingService.tender_asset_account(organisation, method)
        ar_acct = AccountingService._resolve_party_account(
            organisation, customer, 'receivable_account', 'accounts_receivable', '1100')

        lines = [
            (asset_acct, amt, zero),  # DR Cash/Bank per tender
            (ar_acct, zero, amt),     # CR Accounts Receivable
        ]
        ref_date = date or timezone.localdate()
        if not source_ref:
            import uuid
            source_ref = f"CRPAY-{uuid.uuid4().hex}"
        return AccountingService.post_journal_entry(
            organisation,
            description or f"Credit payment – {customer.name}",
            ref_date,
            lines,
            user,
            ref=f"CRPAY-{customer.code or str(customer.id)[:8]}",
            source_type='credit_payment',
            source_ref=source_ref,
        )

    @staticmethod
    def post_bill_approved_journal(organisation, bill, user=None):
        """
        The supplier bill reaches the ledger, line by line (0.4.3):

            DR cost of each line (inventory / expense / fixed asset)   net
            DR the SAME cost account for VAT that is NOT claimable     (added to that line's cost)
            DR 1400 Input VAT                                          claimable VAT only
            CR Accounts Payable                                        gross

        Whether a line's VAT is claimable is decided by apps/tax/input_vat.py (supplier VAT
        status, the business being VAT registered, a hand-made "VAT claimable?" flag with a reason
        code). The decision is stored on the line, so the VAT worksheet reads exactly what was
        booked here. The "share used for taxable supplies" % is NOT applied here (worksheet only).

        A line that bills goods already received on a purchase order (``po_item``) clears Goods
        Received Not Invoiced instead of going to cost again:

            DR GRNI (what the receipt posted)    DR/CR Inventory (price difference)
            DR 1400 Input VAT (or Inventory if not claimable)    CR Accounts Payable

        Lines flagged capitalise=True go to Fixed Assets (1500) and create a FixedAsset register
        record. Stocked lines (physical product on a manual bill) go to Inventory and the stock is
        received at cost including any VAT that was added to cost.
        """
        from apps.tax import input_vat
        from apps.accounting.foundation_accounts import grni_account
        zero = Decimal('0')
        total = Decimal(str(bill.total_amount)).quantize(Decimal('0.01'))

        expense_acct = AccountMappingService.resolve(organisation, 'general_expense_account')
        ap_acct = AccountingService._resolve_party_account(
            organisation, bill.supplier, 'payable_account', 'accounts_payable', '2001')

        items = list(bill.items.select_related('product', 'po_item').all())
        splits = input_vat.split_bill(organisation, bill, items)
        vat_sum = sum((s.vat for s in splits), zero)
        claimable_total = sum((s.claimable for s in splits), zero)
        # ONE mapping for Input VAT: the same account PO receipts and purchase returns use.
        input_vat_acct = AccountMappingService.resolve(organisation, 'vat_input_account') if claimable_total > 0 else None
        net_cost = total - vat_sum

        # Net value of each line: net_cost shared by line value; the last line takes the rounding.
        all_lines_total = sum((Decimal(str(it.line_total or 0)) for it in items), zero)
        nets = []
        running = zero
        for pos, it in enumerate(items):
            if all_lines_total <= 0:
                nets.append(net_cost if pos == 0 else zero)
            elif pos == len(items) - 1:
                nets.append(net_cost - running)
            else:
                n = (net_cost * Decimal(str(it.line_total or 0)) / all_lines_total).quantize(Decimal('0.01'))
                nets.append(n)
                running += n
        if not items:
            nets = [net_cost]

        fa_acct = AccountingService._get_account_by_code(organisation, '1500') \
            if any(getattr(it, 'capitalise', False) for it in items) else None
        mapped_inventory = None
        class_defaults = None
        warehouse = None
        buckets = {}                  # account id -> [account, debit, credit]

        def _add(acct, debit=zero, credit=zero):
            slot = buckets.setdefault(acct.id, [acct, zero, zero])
            slot[1] += debit
            slot[2] += credit

        stock_receipts = []           # (item, cost to receive the stock at)
        capital_regs = []             # (item, cost, claimable vat)
        grni_lines = []               # (item, grni cleared, price difference + cost-added VAT)
        for it, net, sp in zip(items if items else [None], nets, splits):
            to_cost = sp.to_cost
            if it is not None and it.po_item_id and it.po_quantity:
                # Goods already received on a PO: clear GRNI, book only the price difference and VAT.
                if mapped_inventory is None:
                    mapped_inventory = AccountMappingService.resolve(organisation, 'inventory_account')
                cleared = Decimal(str(it.grni_cleared or 0))
                diff = net - cleared
                _add(grni_account(organisation), debit=cleared)
                if diff > 0:
                    _add(mapped_inventory, debit=diff)
                elif diff < 0:
                    _add(mapped_inventory, credit=-diff)
                if to_cost > 0:
                    _add(mapped_inventory, debit=to_cost)
                grni_lines.append((it, diff + to_cost))
                continue
            if it is not None and getattr(it, 'capitalise', False) and fa_acct is not None and net + to_cost > 0:
                _add(fa_acct, debit=net + to_cost)
                capital_regs.append((it, net + to_cost, sp.claimable))
                continue
            if it is not None and not bill.source_purchase_order_id and it.product_id \
                    and it.product.product_type == 'physical' and not getattr(it, 'capitalise', False) and net > 0:
                if mapped_inventory is None:
                    mapped_inventory = AccountMappingService.resolve(organisation, 'inventory_account')
                    class_defaults = AccountMappingService.get_item_class_defaults(organisation)
                row = (class_defaults or {}).get(it.product.product_type)
                inv_acct = it.product.inventory_account or (getattr(row, 'inventory_account', None) if row else None) \
                    or mapped_inventory
                _add(inv_acct, debit=net + to_cost)
                stock_receipts.append((it, net + to_cost))
                continue
            _add(expense_acct, debit=net + to_cost)
        if claimable_total > 0:
            _add(input_vat_acct, debit=claimable_total)

        lines = []
        for acct, debit, credit in buckets.values():
            # A price difference can be a credit on a line that is otherwise debit: net them per account.
            if debit > credit:
                lines.append((acct, debit - credit, zero))
            elif credit > debit:
                lines.append((acct, zero, credit - debit))
        lines.append((ap_acct, zero, net_cost + vat_sum))      # CR Accounts Payable (gross)

        if stock_receipts:
            warehouse = AccountingService.default_receiving_warehouse(organisation)

        existed = JournalEntry.objects.filter(
            organisation=organisation, source_type='bill_approved', source_ref=str(bill.id)).exists()

        # Journal and stock receipt succeed or fail together.
        with transaction.atomic():
            entry = AccountingService.post_journal_entry(
                organisation, f"Bill approved {bill.bill_number}", bill.issue_date,
                lines, user,
                ref=bill.bill_number,
                source_type='bill_approved',
                source_ref=str(bill.id),
            )
            for it, cost in stock_receipts:
                AccountingService._receive_bill_line_stock(organisation, bill, it, cost, warehouse, user)
            if not existed:
                # Only the first posting stores the decision and adjusts stock cost: a retry
                # must not re-decide (supplier status may have changed since it was booked).
                if grni_lines:
                    from apps.purchases.services import add_cost_to_received_stock
                    for it, extra in grni_lines:
                        if extra:
                            add_cost_to_received_stock(it.po_item, extra)
                input_vat.persist_split(bill, splits)

        # Register the FixedAsset(s) for capitalised lines (idempotent; no separate JE).
        for it, cost, claimed in capital_regs:
            CapitalisationService.register_asset_for_bill_line(
                organisation, bill, it, net_share=cost, vat_share=claimed, created_by=user,
            )

        return entry

    # Stock adjustments made before this date were never posted to the ledger and are
    # NOT treated as failures in GL Health (they need an accountant-approved backfill).
    STOCK_ADJUSTMENT_GL_START = date(2026, 11, 14)
    SHRINKAGE_CODE = '5100'

    @staticmethod
    def post_stock_adjustment_journal(organisation, movement, user=None):
        """
        Stock count / write-off / shrinkage / found-stock adjustments reach the ledger.

        Loss (adjustment_out): DR Inventory Shrinkage and Adjustments (5100, cost of
        sales) / CR Inventory. Gain (adjustment_in): DR Inventory / CR the same account.
        Valued at the stock's average cost (the figure the stock valuation uses).
        Idempotent per movement; dated on the movement; period-lock aware (a locked
        month raises, and GL Health lists the adjustment until it is posted).
        Transfers and opening stock are not handled here: transfers move value
        between warehouses (no effect on the ledger) and take-on posts its own entries.
        """
        from django.utils import timezone as _tz
        from apps.inventory.models import StockItem
        mtype = movement.movement_type
        if mtype not in ('adjustment_in', 'adjustment_out') or movement.product_id is None:
            return None
        qty = abs(Decimal(str(movement.quantity)))
        if mtype == 'adjustment_out':
            si = StockItem.objects.filter(
                organisation=organisation, product=movement.product, warehouse=movement.warehouse).first()
            unit = Decimal(str(si.average_cost)) if si and si.average_cost and si.average_cost > 0 \
                else Decimal(str(movement.product.cost_price or 0))
        else:
            unit = Decimal(str(movement.unit_cost or 0))
        value = (qty * unit).quantize(Decimal('0.01'))
        if value <= 0:
            return None
        class_defaults = AccountMappingService.get_item_class_defaults(organisation)
        row = class_defaults.get(movement.product.product_type)
        inv_acct = movement.product.inventory_account or (getattr(row, 'inventory_account', None) if row else None) \
            or AccountMappingService.resolve(organisation, 'inventory_account')
        from apps.inventory.stock_reasons import is_casualty
        casualty = mtype == 'adjustment_out' and is_casualty(getattr(movement, 'reason_code', ''))
        if casualty:
            # fire / theft / flood: its own account and its own line on the Profit & Loss
            from .foundation_accounts import casualty_loss_account
            adj_acct = casualty_loss_account(organisation)
        else:
            adj_acct = AccountingService._get_or_create_account(
                organisation, AccountingService.SHRINKAGE_CODE, 'Inventory Shrinkage and Adjustments',
                AccountType.COST_OF_GOODS)
        zero = Decimal('0')
        if mtype == 'adjustment_out':
            lines = [(adj_acct, value, zero), (inv_acct, zero, value)]
            what = 'Casualty loss' if casualty else 'Stock loss'
        else:
            lines = [(inv_acct, value, zero), (adj_acct, zero, value)]
            what = 'Stock gain'
        reason = (movement.notes or '').strip()[:200]
        return AccountingService.post_journal_entry(
            organisation, f"{what}: {movement.product.sku} x {qty}" + (f" ({reason})" if reason else ""),
            _tz.localtime(movement.created_at).date(),   # the Lagos day, not the UTC day
            lines, user,
            ref=f"ADJ-{str(movement.id)[:8].upper()}",
            source_type='stock_adjustment', source_ref=str(movement.id),
        )

    @staticmethod
    def unposted_stock_adjustments(organisation):
        """Stock adjustment movements (since STOCK_ADJUSTMENT_GL_START) with no ledger entry."""
        from apps.inventory.models import StockMovement
        moves = list(
            StockMovement.objects.filter(
                organisation=organisation, movement_type__in=('adjustment_in', 'adjustment_out'),
                product__isnull=False, unit_cost__gt=0,
                created_at__date__gte=AccountingService.STOCK_ADJUSTMENT_GL_START,
            ).select_related('product')
        )
        if not moves:
            return []
        # A purchase return takes stock out as an adjustment_out move but posts its own
        # journal (source_type 'purchase_return'), so it is never "missing" here, and
        # posting it again as a stock adjustment would count the same goods twice.
        moves = [m for m in moves if m.id not in AccountingService._purchase_return_move_ids(organisation, moves)]
        if not moves:
            return []
        posted = set(JournalEntry.objects.filter(
            organisation=organisation, source_type='stock_adjustment',
            source_ref__in=[str(m.id) for m in moves]).values_list('source_ref', flat=True))
        return [m for m in moves if str(m.id) not in posted]

    @staticmethod
    def _purchase_return_move_ids(organisation, moves):
        """Ids of these stock moves that were made by a purchase return."""
        from apps.purchases.models import PurchaseReturn
        refs = {m.reference for m in moves if m.reference}
        if not refs:
            return set()
        numbers = set(PurchaseReturn.objects.filter(
            organisation=organisation, return_number__in=refs).values_list('return_number', flat=True))
        return {m.id for m in moves if m.reference in numbers}

    @staticmethod
    def default_receiving_warehouse(organisation):
        """Where stock bought on a manual bill is received: the organisation's default
        warehouse, else its oldest active warehouse. Raises a plain error when there is none."""
        from apps.inventory.models import Warehouse
        qs = Warehouse.objects.filter(organisation=organisation)
        wh = qs.filter(is_default=True).first() or qs.filter(is_active=True).order_by('created_at').first() \
            or qs.order_by('created_at').first()
        if wh is None:
            raise ValueError("This bill buys stock but there is no warehouse to receive it into. "
                             "Add a warehouse first, then retry from GL Health.")
        return wh

    @staticmethod
    def _receive_bill_line_stock(organisation, bill, item, net_share, warehouse, user):
        """Receive a stocked bill line into the warehouse once (idempotent per bill line)."""
        from apps.inventory.models import StockMovement
        from apps.inventory.services import InventoryService
        reference = f"BILL-{bill.bill_number}"[:100]
        note = f"Bill line {item.id}"
        if StockMovement.objects.filter(
                organisation=organisation, product=item.product, movement_type='purchase_in',
                reference=reference, notes=note).exists():
            return None
        qty = Decimal(str(item.quantity))
        if qty <= 0:
            return None
        return InventoryService.record_movement(
            organisation=organisation, product=item.product, warehouse=warehouse,
            quantity=qty, movement_type='purchase_in',
            unit_cost=(net_share / qty).quantize(Decimal('0.0001')),
            reference=reference, notes=note, created_by=user,
        )

    @staticmethod
    def post_bill_payment_journal(organisation, bill, payment, user=None, wht_amount=None):
        """DR Accounts Payable (what the payment settles) -> CR Bank/Cash (what leaves the bank).

        With withholding tax (we withhold from the supplier): the bank gets only the NET amount and the
        tax withheld is a liability until it is paid over by the 21st:
            DR Accounts Payable (gross)   CR Bank (net)   CR WHT Payable (tax withheld)
        ``wht_amount`` defaults to the payment's own WHT deduction, when it has one."""
        zero = Decimal('0')
        amount = Decimal(str(payment.amount))
        if wht_amount is None:
            ded = getattr(payment, 'wht_deduction', None) if getattr(payment, 'pk', None) else None
            try:
                wht_amount = Decimal(str(ded.wht_amount)) if ded is not None else zero
            except Exception:
                wht_amount = zero
        wht_amount = Decimal(str(wht_amount or 0))

        ap_acct = AccountingService._resolve_party_account(
            organisation, bill.supplier, 'payable_account', 'accounts_payable', '2001')
        if payment.method == 'cash':
            bank_acct = AccountMappingService.resolve(organisation, 'cash_account')
        else:
            bank_acct = AccountMappingService.resolve(organisation, 'bank_account')

        lines = [
            (ap_acct, amount, zero),
            (bank_acct, zero, amount - wht_amount),
        ]
        if wht_amount > 0:
            from .foundation_accounts import wht_payable_account
            lines.append((wht_payable_account(organisation), zero, wht_amount))
        return AccountingService.post_journal_entry(
            organisation, f"Bill payment {bill.bill_number}", payment.payment_date,
            lines, user,
            ref=f"{bill.bill_number}-PAY",
            source_type='bill_payment',
            source_ref=str(payment.id),
        )

    @staticmethod
    def _expense_entries(organisation, expense):
        """All journal entries ever posted for this expense (original + revisions), oldest first."""
        eid = str(expense.id)
        return list(
            JournalEntry.objects.filter(organisation=organisation, source_type='expense', status='posted')
            .filter(Q(source_ref=eid) | Q(source_ref__startswith=f"{eid}:v"))
            .order_by('created_at', 'id')
        )

    @staticmethod
    def _live_expense_entries(organisation, expense):
        """The expense's entries that have not been reversed."""
        entries = AccountingService._expense_entries(organisation, expense)
        if not entries:
            return []
        reversed_ids = set(
            JournalEntry.objects.filter(
                organisation=organisation, source_type='reversal',
                source_ref__in=[str(e.id) for e in entries],
            ).values_list('source_ref', flat=True)
        )
        return [e for e in entries if str(e.id) not in reversed_ids]

    @staticmethod
    def reverse_expense_journal(organisation, expense, actor=None):
        """
        Take an expense out of the ledger: reverse every live entry posted for it
        (the originals stay, immutable; a dated reversal nets them to zero).

        Each reversal is dated at the ORIGINAL entry's date, so the month the cost
        was booked in is corrected in place (fuel booked in March and edited in
        November leaves March at the new figure and November untouched). That month
        must be open (an administrator grant counts as open); PeriodLockedError
        otherwise. Locks are checked for every entry before anything is written.
        Returns the reversal entries (empty when the expense never reached the ledger).
        """
        live = AccountingService._live_expense_entries(organisation, expense)
        if not live:
            return []
        for entry in live:
            AccountingService.assert_period_open(
                organisation, entry.entry_date, actor, ref=f"EXP-{expense.id}", source='expense_reversal')
        return [AccountingService.reverse_journal_entry(e, actor=actor, entry_date=e.entry_date) for e in live]

    @staticmethod
    def post_expense_journal(organisation, expense, user=None):
        """
        DR Expense account → CR Cash/Bank.

        Idempotent per expense: while a live (un-reversed) entry exists it is
        returned untouched. After an edit reversed it, the expense is posted
        again under a NEW source reference ("<id>:v<n>"), because the original
        reference is taken by the entry that was reversed.
        """
        live = AccountingService._live_expense_entries(organisation, expense)
        if live:
            return live[-1]
        history = AccountingService._expense_entries(organisation, expense)
        source_ref = str(expense.id) if not history else f"{expense.id}:v{len(history) + 1}"
        zero = Decimal('0')
        amount = Decimal(str(expense.amount))

        if expense.is_income:
            # Misc income: DR Cash → CR Other Income
            cash_acct = AccountMappingService.resolve(organisation, 'cash_account')
            revenue_acct = AccountMappingService.resolve(organisation, 'revenue_account')
            lines = [
                (cash_acct, amount, zero),
                (revenue_acct, zero, amount),
            ]
        else:
            # Phase 2 budgeting upgrade: if the expense's category has an
            # explicit GL account mapping, route the debit there instead of
            # the shared bucket — this is what lets Budget Monitoring compute
            # a real per-account "Actual" via BudgetService._actual_for_line.
            # Strict opt-in: every category defaults to no account (null), so
            # this branch is byte-for-byte identical to before unless a human
            # has explicitly mapped that category to a GL account.
            category_account = getattr(getattr(expense, 'category', None), 'account', None)
            if category_account is not None:
                expense_acct = category_account
            else:
                expense_acct = AccountMappingService.resolve(organisation, 'general_expense_account')
            if expense.payment_method in ('bank', 'cheque', 'card'):
                payment_acct = AccountMappingService.resolve(organisation, 'bank_account')
            else:
                payment_acct = AccountMappingService.resolve(organisation, 'cash_account')
            lines = [
                (expense_acct, amount, zero),
                (payment_acct, zero, amount),
            ]

        return AccountingService.post_journal_entry(
            organisation, f"Expense: {expense.description[:80]}", expense.expense_date,
            lines, user,
            ref=f"EXP-{expense.id}",
            source_type='expense',
            source_ref=source_ref,
        )

    @staticmethod
    def post_payroll_journal(organisation, payroll_run, user=None):
        """
        Balanced payroll GL journal.

        Every naira that leaves gross pay must land somewhere, or the entry is
        rejected by post_journal_entry's balance check. The employee-side
        deductions each need their own credit line:

        DR Salaries & Wages Expense        = total_gross LESS leave encashment (see below)
        DR Employer Pension Expense        = total_pension_employer
        DR NSITF Expense                   = total_nsitf
        DR ITF Expense                     = total_itf
        DR Employee Benefits Expense       = employer share of premiums
        ---------------------------------------------------------------------
        CR PAYE Payable                    = total_paye
        CR Pension Payable (emp + empr)    = total_pension_employee + employer
        CR NHF Payable                     = total_nhf
        CR NSITF Payable                   = total_nsitf
        CR ITF Payable                     = total_itf
        CR Employee Benefits Payable       = employee + employer share
        CR Employee Salary Advances        = advances recovered (clears the asset)
        CR Employee Loans Receivable       = loan installments recovered
        CR Other Income                    = penalties withheld
        CR Salaries & Wages Expense        = attendance deductions (cost not incurred)
        CR Net Salaries Payable            = total_net LESS leave encashment (see below)
                                             (Bank is credited when the run is PAID, by
                                             post_payroll_payment_journal)

        Leave encashment (total_encashment) is carved OUT of both the Salaries
        & Wages Expense debit and the Bank/Net-Pay credit here, and posted
        instead as its own DR Accrued Leave (2850) / CR Bank entry by
        post_leave_encashment_settlement — encashing accrued leave settles a
        liability the accrual true-up already recognised; it is not a fresh
        expense. Splitting it into a second entry (rather than adding a third
        line to this one) keeps this journal's total_gross/total_net
        reconciliation intact while still producing a fully balanced pair:
        this entry's Bank credit is short by exactly total_encashment, and the
        settlement entry's own Bank credit makes up the difference, so the
        combined cash credited across both entries still equals total_net.
        """
        zero            = Decimal('0')
        gross_raw       = Decimal(str(payroll_run.total_gross or 0))
        encashment      = Decimal(str(getattr(payroll_run, 'total_encashment', 0) or 0))
        gross           = gross_raw - encashment
        paye            = Decimal(str(payroll_run.total_paye or 0))
        pension_emp     = Decimal(str(payroll_run.total_pension_employee or 0))
        pension_empr    = Decimal(str(payroll_run.total_pension_employer or 0))
        total_pension   = pension_emp + pension_empr
        nhf             = Decimal(str(payroll_run.total_nhf or 0))
        nsitf           = Decimal(str(payroll_run.total_nsitf or 0))
        net             = Decimal(str(payroll_run.total_net or 0)) - encashment
        itf             = Decimal(str(getattr(payroll_run, 'total_itf', 0) or 0))
        benefit_emp     = Decimal(str(getattr(payroll_run, 'total_benefits', 0) or 0))
        benefit_er      = Decimal(str(getattr(payroll_run, 'total_benefits_employer', 0) or 0))

        # Per-payslip deductions that reduce net pay but were never credited by
        # the previous version of this journal - the cause of silent
        # gl_post_status='failed' on any run carrying a penalty, loan or absence.
        def _sum(field):
            try:
                return sum(
                    (Decimal(str(v or 0))
                     for v in payroll_run.payslips.values_list(field, flat=True)),
                    Decimal('0'),
                )
            except Exception:
                return Decimal('0')

        advances   = _sum('advance_deductions')
        loans      = _sum('loan_deductions')
        penalties  = _sum('penalty_deductions')
        attendance = _sum('attendance_deduction')

        salary_acct  = AccountMappingService.resolve(organisation, 'salary_expense_account')
        paye_acct    = AccountMappingService.resolve(organisation, 'paye_account')
        pension_acct = AccountMappingService.resolve(organisation, 'pension_account')
        # Approval is a decision, not a payment: no money has moved. Net pay is
        # owed to employees until the run is paid, so it is a liability. It used
        # to credit Bank here, which put the ledger's Bank ahead of the real
        # bank statement from approval until the transfer (and hid failed or
        # skipped transfers, which must stay as money still owed).
        net_pay_acct = AccountingService.net_salaries_payable_account(organisation)

        # Employer-cost accounts (fall back gracefully if not mapped)
        try:
            nsitf_acct = AccountMappingService.resolve(organisation, 'nsitf_account')
        except Exception:
            nsitf_acct = AccountingService._get_or_create_account(
                organisation, '2500', 'NSITF Payable', AccountType.LIABILITY
            )
        try:
            nhf_acct = AccountMappingService.resolve(organisation, 'nhf_account')
        except Exception:
            nhf_acct = AccountingService._get_or_create_account(
                organisation, '2600', 'NHF Payable', AccountType.LIABILITY
            )

        lines = [
            # -- Debit side --------------------------------------------------
            (salary_acct,  gross,        zero),    # DR Salaries & Wages (employee cost)
            (salary_acct,  pension_empr, zero),    # DR Employer Pension Expense
            (salary_acct,  nsitf,        zero),    # DR NSITF Expense (employer-borne)
            # -- Credit side -------------------------------------------------
            (paye_acct,    zero, paye),            # CR PAYE Payable
            (pension_acct, zero, total_pension),   # CR Pension Payable (employee + employer)
            (net_pay_acct, zero, net),             # CR Net Salaries Payable
        ]
        if nhf > zero:
            lines.append((nhf_acct, zero, nhf))      # CR NHF Payable
        if nsitf > zero:
            lines.append((nsitf_acct, zero, nsitf))  # CR NSITF Payable

        if itf > zero:
            itf_acct = AccountingService._get_or_create_account(
                organisation, '2750', 'ITF Payable', AccountType.LIABILITY
            )
            lines.append((salary_acct, itf, zero))   # DR ITF Expense (employer-borne)
            lines.append((itf_acct, zero, itf))      # CR ITF Payable

        if benefit_emp + benefit_er > zero:
            benefit_acct = AccountingService._get_or_create_account(
                organisation, '2910', 'Employee Benefits Payable', AccountType.LIABILITY
            )
            # The employee share is already inside gross (a deduction from net),
            # so only the employer share adds new expense.
            if benefit_er > zero:
                lines.append((salary_acct, benefit_er, zero))
            lines.append((benefit_acct, zero, benefit_emp + benefit_er))

        if advances > zero:
            advance_acct = AccountingService._get_or_create_account(
                organisation, '1450', 'Employee Salary Advances', AccountType.ASSET
            )
            lines.append((advance_acct, zero, advances))   # CR - clears the asset

        if loans > zero:
            loan_acct = AccountingService._get_or_create_account(
                organisation, '1460', 'Employee Loans Receivable', AccountType.ASSET
            )
            lines.append((loan_acct, zero, loans))         # CR - clears the receivable

        if penalties > zero:
            other_income = AccountingService._get_or_create_account(
                organisation, '4100', 'Other Income', AccountType.REVENUE
            )
            lines.append((other_income, zero, penalties))  # CR Other Income

        if attendance > zero:
            # Salary was debited at full gross; unworked days are cost the
            # business never incurred, so credit the expense back.
            lines.append((salary_acct, zero, attendance))

        entry = AccountingService.post_journal_entry(
            organisation,
            f"Payroll {payroll_run.period_year}-{payroll_run.period_month:02d}",
            payroll_run.payment_date or payroll_run.created_at.date(),
            lines, user,
            ref=f"PAY-{payroll_run.id}",
            source_type='payroll',
            source_ref=str(payroll_run.id),
        )

        if encashment > zero:
            AccountingService.post_leave_encashment_settlement(organisation, payroll_run, user)

        return entry

    @staticmethod
    def net_salaries_payable_account(organisation):
        """Net pay owed to employees. Found by name: 2400 is WHT Payable in the
        standard chart, so the code alone would mix the two liabilities.

        New orgs get it seeded at 2210 (COA_SEED), its own dedicated code — not
        shared with POS Tips Payable, which also used to land on 2900 whenever
        neither had been created yet (see _tips_payable_account). An org that
        already has a 'Net Salaries Payable' account under the old scheme (2900
        or one of the fallback codes) keeps using that same account: the name
        lookup above finds it first, so nothing here renumbers posted data.
        """
        name = 'Net Salaries Payable'
        existing = Account.objects.filter(
            organisation=organisation, name=name, account_type=AccountType.LIABILITY,
        ).first()
        if existing:
            return existing
        for code in ('2210', '2900', '2905', '2915', '2920', '2925'):
            if not Account.objects.filter(organisation=organisation, code=code).exists():
                return AccountingService._get_or_create_account(
                    organisation, code, name, AccountType.LIABILITY
                )
        raise ValueError('No free account code is left for Net Salaries Payable.')

    @staticmethod
    def post_payroll_payment_journal(organisation, payroll_run, user=None):
        """
        DR Net Salaries Payable / CR Bank when a payroll run is paid.

        Pays the FULL total_net, including any leave-encashment portion: both
        the ordinary payroll journal and post_leave_encashment_settlement now
        credit Net Salaries Payable at approval (neither touches Bank), so the
        whole amount owed is cleared together here, once, when the run is
        actually paid.

        Runs approved BEFORE Net Salaries Payable existed credited Bank at
        approval, so there is nothing to clear: those are detected by their
        journal (no line on the payable account) and skipped, which is what
        stops Bank being credited twice.
        """
        from datetime import date as _date
        zero = Decimal('0')
        payable = AccountingService.net_salaries_payable_account(organisation)
        original = JournalEntry.objects.filter(
            organisation=organisation, source_type='payroll', source_ref=str(payroll_run.id),
        ).first()
        encashment_entry = JournalEntry.objects.filter(
            organisation=organisation, source_type='leave_encashment', source_ref=str(payroll_run.id),
        ).first()
        routed_through_payable = (
            (original is not None and original.lines.filter(account=payable).exists())
            or (encashment_entry is not None and encashment_entry.lines.filter(account=payable).exists())
        )
        if original is None or not routed_through_payable:
            return None
        net = Decimal(str(payroll_run.total_net or 0))
        if net <= zero:
            return None
        pay_date = payroll_run.payment_date
        if isinstance(pay_date, str):
            pay_date = _date.fromisoformat(pay_date)
        return AccountingService.post_journal_entry(
            organisation,
            f"Payroll paid {payroll_run.period_year}-{payroll_run.period_month:02d}",
            pay_date or _tzmod.localdate(),
            [(payable, net, zero),
             (AccountMappingService.resolve(organisation, 'bank_account'), zero, net)],
            user, ref=f"PAYPAID-{payroll_run.id}",
            source_type='payroll_payment', source_ref=str(payroll_run.id),
        )

    @staticmethod
    def post_leave_encashment_settlement(organisation, payroll_run, user=None):
        """
        Settle the leave-encashment portion of a payroll run against the
        Accrued Leave liability, as its own entry separate from the ordinary
        payroll journal's gross-expense entry:

        DR Accrued Leave (2850)         = payroll_run.total_encashment
        CR Net Salaries Payable         = payroll_run.total_encashment

        This is a liability settlement (relieving the Accrued Leave liability
        already recognised by post_leave_accrual_true_up), not payroll
        expense — post_payroll_journal has already carved this amount out of
        its Salaries & Wages Expense debit and its Net Salaries Payable
        credit, so this entry supplies the missing payable credit, relieving
        2850 by the same amount. It credits the payable, not Bank: no cash
        moves until the run is actually paid (post_payroll_payment_journal),
        the same reason the ordinary net-pay credit moved off Bank — an
        approval is a decision, not a payment.

        Also decrements PayrollSettings.leave_accrual_last_posted_amount by
        the settled amount, keeping post_leave_accrual_true_up's baseline in
        sync with the GL: available_days already drops the moment
        LeaveEncashmentService.request_encashment increments taken_days, so
        the true-up's day-count-based liability calc would already compute
        the lower post-encashment figure on its own — but without this
        decrement its *delta* (current_liability - last_posted) would also
        try to relieve the same amount a second time, double-crediting the
        expense account. Decrementing the baseline here makes delta land on
        zero for days already settled through this entry.
        """
        zero = Decimal('0')
        amount = Decimal(str(getattr(payroll_run, 'total_encashment', 0) or 0))
        if amount <= zero:
            return None

        from apps.payroll.models import PayrollSettings
        from apps.payroll.services import get_settings as get_payroll_settings

        net_pay_acct = AccountingService.net_salaries_payable_account(organisation)
        accrued_leave_acct = AccountingService._get_or_create_account(
            organisation, '2850', 'Accrued Leave', AccountType.LIABILITY
        )

        lines = [
            (accrued_leave_acct, amount, zero),   # DR Accrued Leave — relieve liability
            (net_pay_acct, zero, amount),          # CR Net Salaries Payable — now owed, not yet paid
        ]

        entry = AccountingService.post_journal_entry(
            organisation,
            f"Leave encashment settlement — {payroll_run.period_year}-{payroll_run.period_month:02d}",
            payroll_run.payment_date or payroll_run.created_at.date(),
            lines, user,
            ref=f"LEAVE-ENCASH-{payroll_run.id}",
            source_type='leave_encashment',
            source_ref=str(payroll_run.id),
        )
        if entry:
            settings_row = get_payroll_settings(organisation)
            settings_row.leave_accrual_last_posted_amount = (
                Decimal(str(settings_row.leave_accrual_last_posted_amount or 0)) - amount
            )
            settings_row.save(update_fields=['leave_accrual_last_posted_amount'])
        return entry

    @staticmethod
    def post_remittance_clearing(remittance, user=None):
        """
        Clear a statutory / benefit liability when it is actually remitted.

        DR <liability account>   = amount paid
        CR Bank                  = amount paid

        Without this the payable accrues forever and the balance sheet
        overstates liabilities by every remittance ever made.
        """
        organisation = remittance.organisation
        amount = Decimal(str(remittance.amount_paid or 0))
        if amount <= Decimal('0'):
            return None

        CODES = {
            'paye':    ('2200', 'PAYE Payable'),
            'pension': ('2300', 'Pension Payable'),
            'nhf':     ('2600', 'NHF Payable'),
            'nsitf':   ('2500', 'NSITF Payable'),
            'itf':     ('2750', 'ITF Payable'),
            'benefit': ('2910', 'Employee Benefits Payable'),
        }
        code, name = CODES.get(remittance.remittance_type, ('2700', 'Accrued Liabilities'))
        liability_acct = AccountingService._get_or_create_account(
            organisation, code, name, AccountType.LIABILITY
        )
        bank_acct = AccountMappingService.resolve(organisation, 'bank_account')

        label = remittance.recipient_name or name
        return AccountingService.post_journal_entry(
            organisation,
            f"Remittance {remittance.get_remittance_type_display()} - {label}",
            remittance.remittance_date or _tzmod.localdate(),
            [
                (liability_acct, amount, Decimal('0')),
                (bank_acct, Decimal('0'), amount),
            ],
            user,
            ref=f"REM-{remittance.id}",
            source_type='remittance',
            source_ref=str(remittance.id),
        )

    @staticmethod
    def post_advance_journal(advance, user=None):
        """
        Disbursing a salary advance.

        DR Employee Salary Advances (asset)  = amount + fee
        CR Bank                              = amount
        CR Salary Advance Fee Income         = fee

        The employee receives the principal; the fee is recoverable alongside
        it, so it is an asset on day one and income at the same moment.
        Recovery is handled inside post_payroll_journal.
        """
        organisation = advance.organisation
        amount = Decimal(str(advance.amount or 0))
        if amount <= Decimal('0'):
            return None

        advance_acct = AccountingService._get_or_create_account(
            organisation, '1450', 'Employee Salary Advances', AccountType.ASSET
        )
        bank_acct = AccountMappingService.resolve(organisation, 'bank_account')
        lines = [
            (advance_acct, amount, Decimal('0')),
            (bank_acct, Decimal('0'), amount),
        ]

        fee = Decimal(str(advance.fee or 0))
        if fee > Decimal('0'):
            fee_acct = AccountingService._get_or_create_account(
                organisation, '4105', 'Salary Advance Fee Income', AccountType.REVENUE
            )
            lines.append((advance_acct, fee, Decimal('0')))
            lines.append((fee_acct, Decimal('0'), fee))

        return AccountingService.post_journal_entry(
            organisation,
            f"Salary advance - {advance.employee}",
            (advance.disbursed_at.date() if advance.disbursed_at else _tzmod.localdate()),
            lines, user,
            ref=f"ADV-{advance.id}",
            source_type='salary_advance',
            source_ref=str(advance.id),
        )

    @staticmethod
    def get_cash_position(organisation):
        """
        Current cash + bank balance from the ledger.

        Used by the salary-advance underwriting gate: advances are funded from
        the employer's own cash, so approving one should not be able to push the
        business below its configured buffer.
        """
        from django.db.models import Sum

        total = Decimal('0')
        for role in ('cash_account', 'bank_account'):
            try:
                acct = AccountMappingService.resolve(organisation, role)
            except Exception:
                continue
            if acct is None:
                continue
            agg = JournalLine.objects.filter(
                account=acct,
                journal_entry__organisation=organisation,
                journal_entry__status='posted',
            ).aggregate(d=Sum('debit'), c=Sum('credit'))
            total += Decimal(str(agg['d'] or 0)) - Decimal(str(agg['c'] or 0))
        return total

    @staticmethod
    def post_leave_accrual_true_up(organisation, as_of, user=None):
        """
        Post ONLY the delta between the current computed leave liability and
        the last-posted figure, to GL account 2850 'Accrued Leave'.

        current liability = Σ available_days × daily_rate, across every paid
        LeaveType/LeaveBalance for the org's current-year balances. The delta
        (never the full amount) is posted so re-running this monthly never
        double-counts; the last-posted amount and timestamp are tracked on
        PayrollSettings for idempotency.

        DR/CR Salaries & Wages Expense vs 2850 Accrued Leave, sized to the
        signed delta (a shrinking liability credits the liability account
        back down and debits the expense in reverse).
        """
        from apps.payroll.constants import WORKING_DAYS_PER_MONTH
        from apps.payroll.models import Employee, LeaveBalance, LeaveType, PayrollSettings
        from apps.payroll.services import get_settings as get_payroll_settings, _d as _pd

        zero = Decimal('0')
        year = as_of.year

        # available_days already reflects taken_days, which
        # LeaveEncashmentService.request_encashment increments the moment an
        # encashment is requested (before it is even paid) — so a settled
        # encashment is already excluded from this liability sum by the time
        # this runs. This is what keeps the true-up from double-relieving days
        # already settled via post_leave_encashment_settlement's dedicated
        # DR-2850/CR-Bank entry: that entry never touches available_days, it
        # only moves cash and closes out the liability side, so the two never
        # compete over the same days.
        balances = (
            LeaveBalance.objects
            .filter(organisation=organisation, year=year, leave_type__is_paid=True)
            .select_related('employee', 'leave_type')
        )
        current_liability = zero
        for b in balances:
            available = b.available_days
            if available <= 0:
                continue
            gross = Decimal(str(b.employee.gross_salary or 0))
            daily_rate = (gross / Decimal(WORKING_DAYS_PER_MONTH)).quantize(Decimal('0.01'))
            current_liability += (daily_rate * available).quantize(Decimal('0.01'))

        # Lock the PayrollSettings row for the read-compute-write span below,
        # matching the select_for_update() convention used throughout
        # apps/subscriptions/payment_engine.py (e.g. its activate() /
        # handle_refund_webhook() paths). Without this, a scheduled monthly
        # run racing a manual backfill for the same org could both read the
        # same last_posted figure, both compute a delta against it, both post
        # a GL entry, and then stomp each other's write-back — this closes
        # that TOCTOU window. get_payroll_settings() does its own
        # get_or_create first (outside the lock) so the row is guaranteed to
        # exist before we lock it here.
        with transaction.atomic():
            settings_row = get_payroll_settings(organisation)
            settings_row = PayrollSettings.objects.select_for_update().get(pk=settings_row.pk)
            last_posted = Decimal(str(settings_row.leave_accrual_last_posted_amount or 0))
            delta = (current_liability - last_posted).quantize(Decimal('0.01'))

            if delta == zero:
                return None

            salary_acct = AccountMappingService.resolve(organisation, 'salary_expense_account')
            accrued_leave_acct = AccountingService._get_or_create_account(
                organisation, '2850', 'Accrued Leave', AccountType.LIABILITY
            )

            if delta > zero:
                lines = [(salary_acct, delta, zero), (accrued_leave_acct, zero, delta)]
            else:
                reverse = -delta
                lines = [(accrued_leave_acct, reverse, zero), (salary_acct, zero, reverse)]

            entry = AccountingService.post_journal_entry(
                organisation,
                f"Leave accrual true-up — {as_of.strftime('%Y-%m')}",
                as_of,
                lines, user,
                ref=f"LEAVE-ACCRUAL-{organisation.id}-{as_of.strftime('%Y%m')}",
                source_type='leave_accrual',
                source_ref=f"{organisation.id}-{as_of.strftime('%Y%m%d')}",
            )
            if entry:
                from django.utils import timezone as _tz
                settings_row.leave_accrual_last_posted_amount = current_liability
                settings_row.leave_accrual_last_posted_at = _tz.now()
                settings_row.save(update_fields=[
                    'leave_accrual_last_posted_amount', 'leave_accrual_last_posted_at',
                ])
            return entry

    @staticmethod
    def post_deferred_tax_journal(organisation, deferred_item, user=None):
        """
        IAS 12 deferred tax journal.
        DTA (diff < 0): DR Deferred Tax Asset (1600) / CR Income Tax Expense (6700)
        DTL (diff > 0): DR Income Tax Expense (6700) / CR Deferred Tax Liability (2800)
        """
        from django.utils import timezone as tz
        zero = Decimal('0')
        amount = deferred_item.deferred_tax_amount
        if amount <= zero:
            return

        dta_acct = AccountingService._get_or_create_account(organisation, '1600', 'Deferred Tax Asset', AccountType.ASSET)
        dtl_acct = AccountingService._get_or_create_account(organisation, '2800', 'Deferred Tax Liability', AccountType.LIABILITY)
        tax_exp_acct = AccountingService._get_or_create_account(organisation, '6700', 'Other Expenses', AccountType.EXPENSE)

        desc = f"Deferred Tax — {deferred_item.get_category_display()} {deferred_item.tax_year}"
        ref = f"DTX-{deferred_item.id}"

        if deferred_item.deferred_type == 'DTA':
            lines = [
                (dta_acct, amount, zero),       # DR DTA
                (tax_exp_acct, zero, amount),   # CR Income Tax Expense
            ]
        else:  # DTL
            lines = [
                (tax_exp_acct, amount, zero),   # DR Income Tax Expense
                (dtl_acct, zero, amount),       # CR DTL
            ]

        return AccountingService.post_journal_entry(
            organisation, desc, tz.localdate(), lines, user,
            ref=ref, source_type='deferred_tax', source_ref=str(deferred_item.id),
        )

    @staticmethod
    def _get_or_create_account(organisation, code, name, account_type):
        """Get or create a GL account by code for this organisation."""
        acct, _ = Account.objects.get_or_create(
            organisation=organisation, code=code,
            defaults={'name': name, 'account_type': account_type, 'is_active': True},
        )
        return acct

    @staticmethod
    def get_gl_health(organisation) -> dict:
        """Return GL health summary and list of failures for this organisation."""
        from apps.sales.models import Invoice
        from apps.bills.models import Bill
        from apps.expenses.models import Expense
        from apps.payroll.models import PayrollRun

        summary = {'posted': 0, 'failed': 0, 'not_configured': 0, 'pending': 0}
        failures = []

        def _process_model(qs, model_name, ref_field, date_field, amount_field=None):
            for obj in qs:
                status = obj.gl_post_status
                summary[status] = summary.get(status, 0) + 1
                if status in ('failed', 'not_configured'):
                    failures.append({
                        'model': model_name,
                        'id': str(obj.id),
                        'number': getattr(obj, ref_field, ''),
                        'error': obj.gl_post_error,
                        'date': str(getattr(obj, date_field, '')),
                        'amount': str(getattr(obj, amount_field, '')) if amount_field else '',
                    })

        _process_model(
            Invoice.objects.filter(organisation=organisation),
            'invoice', 'invoice_number', 'issue_date', 'total_amount',
        )
        _process_model(
            Bill.objects.filter(organisation=organisation),
            'bill', 'bill_number', 'issue_date', 'total_amount',
        )
        _process_model(
            Expense.objects.filter(organisation=organisation),
            'expense', 'id', 'expense_date', 'amount',
        )
        _process_model(
            PayrollRun.objects.filter(organisation=organisation),
            'payroll', 'run_number', 'created_at',
        )
        # Stock adjustments: a count or write-off is never blocked by the ledger, so one
        # that did not reach it has to surface here.
        for m in AccountingService.unposted_stock_adjustments(organisation):
            summary['failed'] = summary.get('failed', 0) + 1
            failures.append({
                'model': 'stock_adjustment',
                'id': str(m.id),
                'number': f"{m.product.sku} x {abs(m.quantity)}",
                'error': 'Stock adjustment is not in the ledger yet (locked period or missing account).',
                'date': str(m.created_at.date()),
                'amount': str(abs(Decimal(str(m.quantity))) * Decimal(str(m.unit_cost or 0))),
            })
        # Till shifts: closing is never blocked by the ledger, so an unposted
        # cash variance has to surface here or a shortfall stays invisible.
        from apps.pos.models import TillSession
        _process_model(
            TillSession.objects.filter(
                organisation=organisation, status=TillSession.Status.CLOSED,
            ).select_related('opened_by'),
            'till', 'id', 'closed_at', 'cash_variance',
        )

        # Goods that arrived but the supplier has not invoiced (WP-B): no VAT is booked until the invoice.
        from apps.purchases.services import PurchaseInvoiceService
        received_not_invoiced = PurchaseInvoiceService.received_not_invoiced(organisation)

        return {
            'summary': summary,
            'failures': failures,
            'received_not_invoiced': received_not_invoiced,
            'cogs_missing_invoices': AccountingService.cogs_missing_count(organisation),
            'reconciliations': AccountingService.gl_health_reconciliations(organisation),
            # 0.4.3: ledger control accounts vs the open items behind them (see control_checks.py)
            'control_checks': AccountingService._control_checks_summary(organisation),
        }

    @staticmethod
    def _control_checks_summary(organisation):
        from . import control_checks
        return control_checks.summary(organisation)

    @staticmethod
    def gl_health_reconciliations(organisation) -> dict:
        """Prove the control accounts tie to their subledgers, and surface the
        PRE-PLUG imbalance (the Take-On Suspense balance) that the always-balancing
        balance sheet would otherwise mask. This is the real 'is the ledger broken?'
        check — a green balance sheet can still hide a plugged imbalance here."""
        from apps.customers.models import Customer
        from apps.bills.models import Bill
        zero = Decimal('0')

        suspense = Account.objects.filter(organisation=organisation, code='3900').first()
        suspense_balance = AccountingService._ledger_balance(suspense) if suspense else zero

        def _recon(name, control_acct, subledger_total):
            control = AccountingService._ledger_balance(control_acct) if control_acct else zero
            variance = control - subledger_total
            return {
                'name': name,
                'control': control,
                'subledger': subledger_total,
                'variance': variance,
                'reconciled': abs(variance) < Decimal('0.01'),
            }

        ar_acct = AccountingService._mapped_or_code(organisation, 'accounts_receivable', '1100')
        ap_acct = AccountingService._mapped_or_code(organisation, 'accounts_payable', '2001')
        inv_acct = AccountingService._mapped_or_code(organisation, 'inventory_account', '1200')

        ar_sub = Customer.objects.filter(organisation=organisation).aggregate(
            t=Sum('outstanding_balance'))['t'] or zero
        ap_sub = Bill.objects.filter(organisation=organisation).aggregate(
            t=Sum('amount_due'))['t'] or zero
        try:
            from apps.inventory.services import InventoryService
            inv_sub = sum(
                (getattr(i, 'total_value', zero) or zero)
                for i in InventoryService.get_stock_valuation(organisation)
            ) or zero
        except Exception:
            inv_sub = zero

        # Cash Over & Short must equal the shortfalls recorded on closed tills.
        # This is the check that survives a lying status flag: if a variance
        # never reached the ledger, the two sides disagree and it is visible
        # here regardless of what gl_post_status claims.
        from apps.pos.models import TillSession
        till_variance = TillSession.objects.filter(
            organisation=organisation, status=TillSession.Status.CLOSED,
        ).aggregate(t=Sum('cash_variance'))['t'] or zero
        over_short_acct = Account.objects.filter(
            organisation=organisation, code='6800',
        ).first()

        subledgers = [
            _recon('Accounts Receivable', ar_acct, Decimal(str(ar_sub))),
            _recon('Accounts Payable', ap_acct, Decimal(str(ap_sub))),
            _recon('Inventory', inv_acct, Decimal(str(inv_sub))),
            # A shortfall is negative on the session and a debit (positive) in
            # the expense account, hence the sign flip.
            _recon('Till Cash Over & Short', over_short_acct, -Decimal(str(till_variance))),
        ]
        # The balance sheet shows any gap between assets and liabilities + equity
        # on an "Unreconciled difference" line. A non-zero one is a ledger fault.
        unreconciled = AccountingService.balance_sheet(organisation)['unreconciled_amount']
        return {
            'pre_plug_imbalance': suspense_balance,   # the real break the auto-plug hides
            'is_balanced': abs(suspense_balance) < Decimal('0.01'),
            'unreconciled_difference': unreconciled,
            'ledger_out_of_balance': unreconciled != 0,
            'subledgers': subledgers,
            'all_reconciled': (
                all(s['reconciled'] for s in subledgers)
                and abs(suspense_balance) < Decimal('0.01')
                and unreconciled == 0
            ),
        }

    @staticmethod
    def period_close_checklist(organisation, year=None, month=None) -> dict:
        """Month-end readiness checklist that gates locking a period.

        Reuses GL Health: the ledger must have no failed/unmapped postings, the
        Take-On Suspense must be zero, and every subledger must tie to its control
        account. `ready` is True only when all checks pass.
        """
        health = AccountingService.get_gl_health(organisation)
        recon = health.get('reconciliations', {})
        summary = health.get('summary', {})
        failed = (summary.get('failed', 0) or 0) + (summary.get('not_configured', 0) or 0)

        unreconciled = [s['name'] for s in recon.get('subledgers', []) if not s.get('reconciled')]
        checks = [
            {
                'key': 'no_failed_gl',
                'label': 'No failed or unmapped GL postings',
                'passed': failed == 0,
                'detail': '' if failed == 0 else f'{failed} posting(s) need attention in GL Health.',
            },
            {
                'key': 'suspense_zero',
                'label': 'Take-On Suspense is zero',
                'passed': bool(recon.get('is_balanced', True)),
                'detail': '' if recon.get('is_balanced', True)
                          else f"Suspense balance: {recon.get('pre_plug_imbalance')}",
            },
            {
                'key': 'subledgers_reconciled',
                'label': 'Subledgers tie to their control accounts',
                'passed': bool(recon.get('all_reconciled', True)),
                'detail': ' '.join(filter(None, [
                    ('Variance in: ' + ', '.join(unreconciled)) if unreconciled else '',
                    f"The books are out of balance by {recon.get('unreconciled_difference')}."
                    if recon.get('ledger_out_of_balance') else '',
                ])),
            },
        ]
        return {'ready': all(c['passed'] for c in checks), 'checks': checks}

    @staticmethod
    @transaction.atomic
    def close_year(organisation, fiscal_year, created_by=None):
        """Post a year-end closing entry that zeroes the P&L accounts and crystallises
        the net result into Retained Earnings (3100) — IFRS/GAAP year-end close.

        The year ends on the end date of the organisation's FiscalYear record for
        `fiscal_year`. An organisation with no FiscalYear records at all is treated as
        a calendar-year business (31 December). If its other fiscal years are NOT
        1 January to 31 December and the requested year has no record, the close is
        refused rather than guessed at 31 December.

        A successful close then locks every month of the year and marks it closed
        (one transaction with the journal). A year that has not ended is refused,
        and so is re-closing while the year-end month is still locked.

        Non-destructive: re-running for the same year reverses the prior close first,
        on the prior close's own date.
        P&L account balances are computed EXCLUDING this year's own close entries (and
        their reversals), so the gross result is used regardless of re-closes, while
        earlier years' closes stay in force and are not counted again.

        The P&L *report* reads source documents, so it is unaffected. The balance sheet
        reads the GL, so after closing its 'Current Year Earnings' line drops to zero and
        Retained Earnings rises by the same amount (no double count).
        """
        import uuid
        from datetime import date as _date
        zero = Decimal('0')
        from .models import FiscalYear
        fy_record = FiscalYear.objects.filter(organisation=organisation, year=int(fiscal_year)).first()
        if fy_record is not None:
            year_end = fy_record.end_date
        else:
            non_calendar = [
                fy for fy in FiscalYear.objects.filter(organisation=organisation)
                if (fy.start_date.month, fy.start_date.day) != (1, 1)
                or (fy.end_date.month, fy.end_date.day) != (12, 31)
            ]
            if non_calendar:
                raise ValueError(
                    f"Fiscal year {fiscal_year} is not set up. Your fiscal year does not run "
                    f"1 January to 31 December, so create fiscal year {fiscal_year} in "
                    f"Accounting, Periods first. The year was not closed.")
            year_end = _date(int(fiscal_year), 12, 31)
        from django.utils import timezone as _tz
        if year_end >= _tz.localdate():
            raise ValueError(
                f"{fiscal_year} has not ended yet (it runs to {year_end:%d %B %Y}). "
                f"You can close it after that date. The year was not closed.")
        if AccountingService.is_period_locked(organisation, year_end, user=created_by):
            closed = fy_record is not None and fy_record.is_closed
            raise ValueError(
                (f"{fiscal_year} is already closed. " if closed else "")
                + f"Unlock {year_end:%B %Y} first (Accounting, Periods), then close the year again.")
        # Unique per-attempt source_ref (post_journal_entry dedupes by exact source_ref,
        # so re-closing must NOT reuse the same ref) + prefix match to find prior closes.
        ref_prefix = f'year-end-close-{fiscal_year}'
        source_ref = f'{ref_prefix}-{uuid.uuid4().hex[:12]}'

        prior = JournalEntry.objects.filter(
            organisation=organisation, source_type='year_end_close',
            source_ref__startswith=ref_prefix, status='posted',
        )
        # Reversed on the prior close's own date, not today: otherwise the books at
        # year end would carry both the old close and the new one.
        reversed_ids = set(JournalEntry.objects.filter(
            organisation=organisation, source_type='reversal',
            source_ref__in=[str(e.id) for e in prior],
        ).values_list('source_ref', flat=True))
        for old in prior:
            if str(old.id) not in reversed_ids:
                AccountingService.reverse_journal_entry(old, actor=created_by, entry_date=old.entry_date)

        re_acct = AccountingService._get_account_by_code(organisation, '3100')
        if re_acct is None:
            raise ValueError("Retained Earnings account (3100) not found.")

        # Gross operating result must ignore BOTH prior closing entries AND their
        # reversals, so re-closing (which reverses the old close) stays idempotent.
        close_ids = {
            str(i) for i in JournalEntry.objects.filter(
                organisation=organisation, source_type='year_end_close',
                source_ref__startswith=ref_prefix,
            ).values_list('id', flat=True)
        }

        def _gross_balance(acct):
            q = JournalLine.objects.filter(
                journal_entry__organisation=organisation, account=acct,
                journal_entry__status='posted',
                journal_entry__entry_date__lte=year_end,
            ).exclude(id__in=JournalLine.objects.filter(
                journal_entry__organisation=organisation,
                journal_entry__source_type='year_end_close',
                journal_entry__source_ref__startswith=ref_prefix,
            ).values('id')).exclude(
                Q(journal_entry__source_type='reversal',
                  journal_entry__source_ref__in=close_ids)
            )
            agg = q.aggregate(d=Sum('debit'), c=Sum('credit'))
            d = agg['d'] or zero
            c = agg['c'] or zero
            return (c - d) if acct.account_type == AccountType.REVENUE else (d - c)

        pl_accounts = Account.objects.filter(
            organisation=organisation, is_active=True,
            account_type__in=[AccountType.REVENUE, AccountType.EXPENSE, AccountType.COST_OF_GOODS],
        )
        lines = []
        net = zero
        for acct in pl_accounts:
            bal = _gross_balance(acct)
            if bal == 0:
                continue
            if acct.account_type == AccountType.REVENUE:
                lines.append((acct, bal, zero))   # DR revenue to zero its credit balance
                net += bal
            else:
                lines.append((acct, zero, bal))   # CR expense/COGS to zero its debit balance
                net -= bal

        if not lines:
            AccountingService._lock_year(organisation, int(fiscal_year), year_end, created_by)
            return {'entry': None, 'net_profit': zero, 'fiscal_year': int(fiscal_year)}

        if net > 0:
            lines.append((re_acct, zero, net))    # profit → CR Retained Earnings
        else:
            lines.append((re_acct, -net, zero))   # loss → DR Retained Earnings

        entry = AccountingService.post_journal_entry(
            organisation, f"Year-end close {fiscal_year}", year_end,
            lines, created_by,
            ref=f'YEC-{fiscal_year}', source_type='year_end_close', source_ref=source_ref,
        )
        AccountingService._lock_year(organisation, int(fiscal_year), year_end, created_by)
        return {'entry': entry, 'net_profit': net, 'fiscal_year': int(fiscal_year)}

    @staticmethod
    def _lock_year(organisation, year, year_end, user=None):
        """Create any missing monthly periods of a fiscal year, lock them all and
        mark the year closed. Runs inside close_year's transaction."""
        import calendar
        from datetime import date as _date
        from django.utils import timezone as _tz
        from .models import FiscalYear

        fy = FiscalYear.all_objects.filter(organisation=organisation, year=year).first()
        if fy is None:
            fy = FiscalYear.objects.create(
                organisation=organisation, year=year,
                start_date=_date(year, 1, 1), end_date=year_end)
        elif fy.is_deleted:
            fy.restore()

        now = _tz.now()
        y, m, number = fy.start_date.year, fy.start_date.month, 1
        while (y, m) <= (fy.end_date.year, fy.end_date.month):
            period = FinancialPeriod.all_objects.filter(organisation=organisation, year=y, month=m).first()
            if period is None:
                period = FinancialPeriod(
                    organisation=organisation, year=y, month=m, period_number=number,
                    start_date=max(fy.start_date, _date(y, m, 1)),
                    end_date=min(fy.end_date, _date(y, m, calendar.monthrange(y, m)[1])))
            elif period.is_deleted:
                period.restore()
            period.fiscal_year = fy
            if not period.is_locked:
                period.is_locked, period.locked_by, period.locked_at = True, user, now
            period.save()
            m, number = m + 1, number + 1
            if m > 12:
                y, m = y + 1, 1

        fy.is_closed = True
        fy.save(update_fields=['is_closed'])
        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.UPDATE, user=user, organisation=organisation,
                model_name='FiscalYear', object_id=str(fy.id), object_repr=str(fy),
                changes={'event': 'fiscal_year_closed', 'year': year}, is_owner_action=True,
            )
        except Exception:
            logger.warning("Failed to write year close audit log", exc_info=True)

    @staticmethod
    def retry_gl_post(organisation, model_name: str, object_id: str, user=None):
        """Retry a failed GL post for a given model/id."""
        from .exceptions import PeriodLockedError
        try:
            return AccountingService._retry_gl_post(organisation, model_name, object_id, user)
        except PeriodLockedError as e:
            return False, str(e)

    @staticmethod
    def _retry_gl_post(organisation, model_name: str, object_id: str, user=None):
        from .exceptions import GLAccountNotConfigured

        model_name = model_name.lower()
        if model_name == 'invoice':
            from apps.sales.models import Invoice
            obj = Invoice.objects.get(id=object_id, organisation=organisation)
            if obj.status == Invoice.Status.VOIDED:
                return False, "This invoice is voided; nothing to post."
            success, err = safe_post_gl(
                AccountingService.post_sale_journal, organisation, obj, user,
                model_instance=obj,
            )
        elif model_name == 'bill':
            from apps.bills.models import Bill
            obj = Bill.objects.get(id=object_id, organisation=organisation)
            if obj.status == Bill.VOIDED:
                return False, "This bill is voided; nothing to post."
            if obj.source_purchase_order_id and obj.source_purchase_order.billed_before_receipt:
                # A bill made by "Convert to bill" before the goods arrived is booked by the PO's own
                # journal. Re-posting it as a normal approved bill would book the cost twice.
                # Retry the PO journal instead. (A bill recorded from the supplier's invoice for goods
                # already received posts as a normal bill: it clears Goods Received Not Invoiced.)
                from apps.purchases.services import retry_po_bill_journal
                success, err = safe_post_gl(
                    retry_po_bill_journal, obj, user, model_instance=obj,
                )
            else:
                success, err = safe_post_gl(
                    AccountingService.post_bill_approved_journal, organisation, obj, user,
                    model_instance=obj,
                )
        elif model_name == 'expense':
            from apps.expenses.models import Expense
            obj = Expense.objects.get(id=object_id, organisation=organisation)
            success, err = safe_post_gl(
                AccountingService.post_expense_journal, organisation, obj, user,
                model_instance=obj,
            )
        elif model_name == 'payroll':
            from apps.payroll.models import PayrollRun
            obj = PayrollRun.objects.get(id=object_id, organisation=organisation)
            success, err = safe_post_gl(
                AccountingService.post_payroll_journal, organisation, obj, user,
                model_instance=obj,
            )
        elif model_name == 'stock_adjustment':
            from apps.inventory.models import StockMovement
            movement = StockMovement.objects.get(id=object_id, organisation=organisation)
            if AccountingService._purchase_return_move_ids(organisation, [movement]):
                return False, ("This stock movement came from a purchase return, which posts its own "
                               "journal. Posting it again would count the goods twice.")
            success, err = safe_post_gl(
                AccountingService.post_stock_adjustment_journal, organisation, movement, user)
        elif model_name == 'till':
            from apps.pos.models import TillSession
            from apps.pos.till_services import TillService
            obj = TillSession.objects.get(id=object_id, organisation=organisation)
            success, err = TillService.post_variance(obj, user)
        else:
            return False, f"Unknown model: {model_name}"

        return success, err


class CapitalisationService:
    """
    Single writer for fixed-asset ACQUISITION journals.

    Every asset that enters the register on a purchase (direct on the asset form, or
    capitalised from a bill/expense line) posts the currently-missing debit to Fixed
    Assets here — DR 1500 Fixed Assets / CR funding (Bank / Cash / AP / Owner Capital).
    Without this the balance sheet's 1500 stays at 0 while the register shows the cost,
    and the asset's cost is double-expensed. This service closes that gap.

    Assets brought on via the opening-balance / take-on flow do NOT post here — that
    flow posts its own DR 1500 / CR 1510 / CR 3900 take-on entry.

    Idempotency: keyed on (org, source_type='asset_acquisition', source_ref) so a bill
    re-approval or a repeated save never double-posts.
    """

    DEFAULT_THRESHOLD = Decimal('100000')

    # funding_source → AccountMapping role for the credit leg.
    FUNDING_ROLE = {
        FixedAsset.FUND_BANK: 'bank_account',
        FixedAsset.FUND_CASH: 'cash_account',
        FixedAsset.FUND_PAYABLE: 'accounts_payable',
    }

    @staticmethod
    def get_threshold(organisation) -> Decimal:
        """Org-configurable capitalisation threshold; assets below it should be
        expensed, not capitalised. Falls back to the ₦100,000 default."""
        val = getattr(organisation, 'fixed_asset_capitalisation_threshold', None)
        if val is None:
            return CapitalisationService.DEFAULT_THRESHOLD
        try:
            return Decimal(str(val))
        except Exception:
            return CapitalisationService.DEFAULT_THRESHOLD

    @staticmethod
    def should_capitalise(organisation, cost) -> bool:
        """True if `cost` meets/exceeds the org threshold (i.e. capitalise vs expense).
        Used by the bill-line path to decide the tax/book channel."""
        try:
            return Decimal(str(cost or 0)) >= CapitalisationService.get_threshold(organisation)
        except Exception:
            return False

    @staticmethod
    def _fixed_asset_account(organisation, asset=None):
        """The Fixed Assets GL account — the asset's linked account, else its asset
        type's fixed-asset account, else 1500."""
        if asset is not None and asset.account_id:
            return asset.account
        at = getattr(asset, 'asset_type', None) if asset is not None else None
        if at and at.fixed_asset_account_id:
            return at.fixed_asset_account
        return AccountingService._get_account_by_code(organisation, '1500')

    @staticmethod
    def _resolve_funding_account(organisation, funding_source, funding_account=None):
        if funding_account is not None:
            return funding_account
        if funding_source == FixedAsset.FUND_EQUITY:
            # Owner's / Capital Introduced — 3001 Owner Equity.
            return AccountingService._get_or_create_account(
                organisation, '3001', 'Owner Equity', AccountType.EQUITY
            )
        role = CapitalisationService.FUNDING_ROLE.get(funding_source)
        if not role:
            return None
        return AccountMappingService.resolve(organisation, role)

    @staticmethod
    @transaction.atomic
    def post_acquisition(organisation, asset, funding_source=None, funding_account=None,
                         created_by=None, source_type='asset_acquisition', source_ref=None):
        """
        Post DR Fixed Assets (1500) / CR funding for a capitalised asset.

        Returns the JournalEntry, or None when nothing should post (no cost, take-on
        funding, or already posted). Idempotent on source_type+source_ref. Never
        raises for a missing funding/asset account — records the reason on the asset
        (acquisition_error) so it surfaces without blocking asset creation.
        """
        cost = Decimal(str(asset.purchase_cost or 0))
        funding_source = funding_source or asset.funding_source
        source_ref = source_ref or f"asset:{asset.pk}"

        if cost <= 0 or funding_source in (FixedAsset.FUND_NONE, FixedAsset.CAP_OPENING):
            return None
        if asset.acquisition_posted:
            return None

        fa_acct = CapitalisationService._fixed_asset_account(organisation, asset)
        if not fa_acct:
            CapitalisationService._stamp_error(asset, "Fixed Assets account (1500) not found")
            return None
        try:
            credit_acct = CapitalisationService._resolve_funding_account(
                organisation, funding_source, funding_account
            )
        except Exception as e:
            CapitalisationService._stamp_error(asset, f"Funding account not configured: {e}")
            return None
        if credit_acct is None:
            CapitalisationService._stamp_error(asset, f"Unknown funding source '{funding_source}'")
            return None

        entry = AccountingService.post_journal_entry(
            organisation,
            description=f"Asset acquisition — {asset.asset_code} {asset.name}".strip(' —'),
            entry_date=asset.purchase_date,
            lines=[(fa_acct, cost, Decimal('0')), (credit_acct, Decimal('0'), cost)],
            created_by=created_by,
            ref='FA',
            source_type=source_type,
            source_ref=source_ref,
        )
        FixedAsset.objects.filter(pk=asset.pk).update(
            acquisition_posted=True, acquisition_error='', source_document_ref=source_ref,
        )
        asset.acquisition_posted = True
        asset.acquisition_error = ''
        return entry

    @staticmethod
    def _stamp_error(asset, message):
        logger.warning("Asset acquisition post skipped for %s: %s",
                       getattr(asset, 'asset_code', asset.pk), message)
        FixedAsset.objects.filter(pk=asset.pk).update(acquisition_error=message[:500])
        asset.acquisition_error = message[:500]

    @staticmethod
    def _next_asset_code(organisation):
        """Generate the next unique FA-XXXX asset code for this org."""
        import re
        max_n = 0
        for code in FixedAsset.objects.filter(
            organisation=organisation, asset_code__startswith='FA-'
        ).values_list('asset_code', flat=True):
            m = re.search(r'(\d+)$', code or '')
            if m:
                max_n = max(max_n, int(m.group(1)))
        n = max_n + 1
        code = f"FA-{n:04d}"
        while FixedAsset.objects.filter(organisation=organisation, asset_code=code).exists():
            n += 1
            code = f"FA-{n:04d}"
        return code

    @staticmethod
    def register_asset_for_bill_line(organisation, bill, line, net_share=None,
                                     vat_share=None, created_by=None):
        """
        Create (idempotently) the FixedAsset register record for a capitalised bill
        line. Does NOT post a separate acquisition journal — the bill's own approval
        journal carries the DR 1500 (redirected from the expense account), so the
        asset is stamped acquisition_posted=True here.

        net_share is the VAT-exclusive capitalised cost for this line (the amount that
        was debited to 1500); vat_share is its §27(2) input-tax evidence.
        """
        source_ref = f"bill_line:{line.id}"
        existing = FixedAsset.objects.filter(
            organisation=organisation, source_document_ref=source_ref
        ).first()
        if existing:
            return existing

        cost = Decimal(str(net_share if net_share is not None else (line.line_total or 0)))
        raw_cat = (getattr(line, 'asset_category', '') or '').strip()
        valid_cats = {c for c, _ in FixedAsset.CATEGORY_CHOICES}
        category = raw_cat if raw_cat in valid_cats else FixedAsset.OTHER
        vat_amt = Decimal(str(vat_share)) if vat_share else None
        return FixedAsset.objects.create(
            organisation=organisation,
            name=(getattr(line, 'description', '') or 'Capitalised asset')[:200],
            asset_code=CapitalisationService._next_asset_code(organisation),
            category=category,
            purchase_date=bill.issue_date,
            purchase_cost=cost,
            useful_life_years=getattr(line, 'useful_life_years', None) or 5,
            funding_source=FixedAsset.FUND_PAYABLE,
            capitalisation_source=FixedAsset.CAP_BILL,
            source_document_ref=source_ref,
            acquisition_posted=True,   # the bill's approval JE carries the DR 1500
            qualifying_cost=cost,
            input_tax_paid=bool(vat_amt and vat_amt > 0),
            input_tax_amount=vat_amt,
        )

    @staticmethod
    @transaction.atomic
    def set_asset_opening_balance(organisation, asset, accumulated_depreciation=None, created_by=None):
        """
        Take-on an existing (already-owned) asset via the opening-balance flow:

            DR 1500 Fixed Assets        = gross cost
            CR 1510 Accumulated Dep.    = depreciation to date
            CR 3900 Take-On Suspense    = net book value (the plug)

        Seeds one opening DepreciationEntry equal to accumulated-dep-to-date so future
        depreciation runs continue from the correct NBV. Idempotent per asset. Assets
        taken on this way do NOT post a purchase acquisition (funding is 'none').
        """
        from .models import DepreciationEntry
        zero = Decimal('0')
        gross = Decimal(str(asset.purchase_cost or 0))
        accum = Decimal(str(accumulated_depreciation or 0))
        if gross <= 0 or asset.acquisition_posted:
            return None
        accum = max(zero, min(accum, gross))
        nbv = gross - accum

        fa = CapitalisationService._fixed_asset_account(organisation, asset)
        acc_dep = AccountingService._get_account_by_code(organisation, '1510')
        suspense = AccountingService.get_or_create_suspense_account(organisation)
        if not fa or not acc_dep:
            CapitalisationService._stamp_error(
                asset, "Fixed Asset / Accumulated Depreciation account missing"
            )
            return None

        lines = [(fa, gross, zero)]
        if accum > 0:
            lines.append((acc_dep, zero, accum))
        if nbv > 0:
            lines.append((suspense, zero, nbv))

        source_ref = f"asset_takeon:{asset.pk}"
        entry = AccountingService.post_journal_entry(
            organisation,
            description=f"Asset take-on — {asset.asset_code} {asset.name}".strip(' —'),
            entry_date=asset.purchase_date,
            lines=lines,
            created_by=created_by,
            ref='FA-OPEN',
            source_type='asset_takeon',
            source_ref=source_ref,
        )
        if accum > 0:
            DepreciationEntry.objects.get_or_create(
                organisation=organisation, asset=asset,
                period_year=asset.purchase_date.year, period_month=asset.purchase_date.month,
                defaults={
                    'depreciation_amount': accum, 'accumulated_to_date': accum,
                    'net_book_value': nbv,
                },
            )
        FixedAsset.objects.filter(pk=asset.pk).update(
            acquisition_posted=True, acquisition_error='', source_document_ref=source_ref,
            capitalisation_source=FixedAsset.CAP_OPENING, funding_source=FixedAsset.FUND_NONE,
        )
        asset.acquisition_posted = True
        return entry

    @staticmethod
    def gl_reconciliation(organisation, as_of=None):
        """
        Prove the fixed-asset register ties to the general ledger.

        Compares the sub-ledger (asset register + depreciation entries) against the
        posted GL (Fixed Asset + Accumulated Depreciation accounts, read via the
        sub-type taxonomy so multiple such accounts aggregate), reports the variance
        with a zero target, decomposes the Take-On Suspense (3900) balance by source,
        and lists any assets whose acquisition never posted. This is the control that
        makes the ₦94m-class defect visible instead of masking it.
        """
        zero = Decimal('0')
        assets = FixedAsset.objects.filter(
            organisation=organisation, is_active=True, disposal_date__isnull=True
        )
        reg_cost = sum((Decimal(str(a.purchase_cost or 0)) for a in assets), zero)
        reg_accum = DepreciationEntry.objects.filter(
            organisation=organisation, asset__in=assets
        ).aggregate(t=Sum('depreciation_amount'))['t'] or zero
        reg_nbv = reg_cost - reg_accum

        def _sum_accounts(codes, subtype_names):
            accts = Account.objects.filter(organisation=organisation).filter(
                Q(code__in=codes) | Q(sub_type__name__in=subtype_names)
            ).distinct()
            return sum((AccountingService._ledger_balance(a, as_of=as_of) for a in accts), zero)

        gl_cost = _sum_accounts(['1500'], ['Fixed Asset'])
        gl_accum_contra = _sum_accounts(['1510'], ['Accum. Depreciation'])  # negative
        gl_accum_magnitude = -gl_accum_contra
        gl_net = gl_cost + gl_accum_contra

        suspense = Account.objects.filter(organisation=organisation, code='3900').first()
        suspense_balance = AccountingService._ledger_balance(suspense, as_of=as_of) if suspense else zero
        suspense_by_source = []
        if suspense:
            rows = JournalLine.objects.filter(
                journal_entry__organisation=organisation, account=suspense,
                journal_entry__status='posted',
            )
            if as_of:
                rows = rows.filter(journal_entry__entry_date__lte=as_of)
            agg = rows.values('journal_entry__source_type').annotate(d=Sum('debit'), c=Sum('credit'))
            for r in agg:
                bal = (r['c'] or zero) - (r['d'] or zero)  # equity is credit-normal
                if bal != 0:
                    suspense_by_source.append({
                        'source_type': r['journal_entry__source_type'] or '(manual)',
                        'balance': bal,
                    })

        missing = [
            {'id': str(a.id), 'asset_code': a.asset_code, 'name': a.name,
             'cost': a.purchase_cost, 'error': a.acquisition_error}
            for a in assets
            if Decimal(str(a.purchase_cost or 0)) > 0 and not a.acquisition_posted
        ]

        var_cost = reg_cost - gl_cost
        var_accum = reg_accum - gl_accum_magnitude
        var_nbv = reg_nbv - gl_net
        return {
            'register': {'cost': reg_cost, 'accumulated_depreciation': reg_accum, 'net_book_value': reg_nbv},
            'gl': {'cost': gl_cost, 'accumulated_depreciation': gl_accum_magnitude, 'net_book_value': gl_net},
            'variance': {'cost': var_cost, 'accumulated_depreciation': var_accum, 'net_book_value': var_nbv},
            'suspense_balance': suspense_balance,
            'suspense_by_source': suspense_by_source,
            'assets_missing_acquisition': missing,
            'reconciled': abs(var_cost) < Decimal('0.01') and abs(var_nbv) < Decimal('0.01'),
            'as_of': str(as_of) if as_of else None,
        }

    @staticmethod
    def beginning_balances_summary(organisation):
        """Consolidated take-on / opening-balance status for the Beginning Balances page.

        Surfaces the Take-On Suspense (3900) plug prominently: a non-zero balance after
        take-on means the opening balances are incomplete or unbalanced and must be
        cleared before go-live. Control balances resolve through the GL mapping so a
        remapped AR/AP/Inventory account is reflected here too.
        """
        zero = Decimal('0')

        suspense = Account.objects.filter(organisation=organisation, code='3900').first()
        suspense_balance = AccountingService._ledger_balance(suspense) if suspense else zero
        suspense_by_source = []
        if suspense:
            agg = JournalLine.objects.filter(
                journal_entry__organisation=organisation, account=suspense,
                journal_entry__status='posted',
            ).values('journal_entry__source_type').annotate(d=Sum('debit'), c=Sum('credit'))
            for r in agg:
                bal = (r['c'] or zero) - (r['d'] or zero)  # equity is credit-normal
                if bal != 0:
                    suspense_by_source.append({
                        'source_type': r['journal_entry__source_type'] or '(manual)',
                        'balance': bal,
                    })

        # GL accounts carrying an opening balance
        opening_accts = Account.objects.filter(
            organisation=organisation, opening_balance__isnull=False,
        ).exclude(opening_balance=zero)
        accounts_with_opening = opening_accts.count()
        opening_total = sum((Decimal(str(a.opening_balance or 0)) for a in opening_accts), zero)

        # Subledger control accounts (resolve via mapping, fall back to default code)
        ar = AccountingService._mapped_or_code(organisation, 'accounts_receivable', '1100')
        ap = AccountingService._mapped_or_code(organisation, 'accounts_payable', '2001')
        inv = AccountingService._mapped_or_code(organisation, 'inventory_account', '1200')
        controls = {
            'accounts_receivable': AccountingService._ledger_balance(ar) if ar else zero,
            'accounts_payable': AccountingService._ledger_balance(ap) if ap else zero,
            'inventory': AccountingService._ledger_balance(inv) if inv else zero,
        }

        has_takeon = JournalEntry.objects.filter(
            organisation=organisation, source_type='opening_balance', status='posted',
        ).exists()

        is_zero = abs(suspense_balance) < Decimal('0.01')
        return {
            'suspense': {
                'balance': suspense_balance,
                'by_source': suspense_by_source,
                'is_zero': is_zero,
            },
            'accounts_with_opening': accounts_with_opening,
            'opening_total': opening_total,
            'controls': controls,
            'has_takeon': has_takeon,
            'balanced': is_zero,
        }

    @staticmethod
    @transaction.atomic
    def dispose_asset(organisation, asset, proceeds=None, disposal_date=None,
                      proceeds_funding='bank', created_by=None):
        """
        Derecognise a disposed/sold asset (IFRS for SMEs §17.27-30):

            DR Bank/Cash/Receivable     = proceeds
            DR 1510 Accumulated Dep.    = accumulated depreciation (clear the contra)
            CR 1500 Fixed Assets        = original cost
            CR/DR Gain-or-Loss (4200)   = balancing figure (proceeds − NBV)

        Marks the asset disposed and inactive. Idempotent per asset. Book gain/loss
        only — the tax (chargeable-gains) treatment is handled by the gated tax track.
        """
        from django.utils import timezone as _tz
        zero = Decimal('0')
        if asset.disposal_date:
            return None
        disposal_date = AccountingService._coerce_date(disposal_date) if disposal_date else _tz.localdate()
        AccountingService.assert_period_open(organisation, disposal_date, created_by, source='asset_disposal')
        proceeds = Decimal(str(proceeds or 0))
        gross = Decimal(str(asset.purchase_cost or 0))
        accum = Decimal(str(asset.accumulated_depreciation or 0))
        nbv = gross - accum
        gain = proceeds - nbv

        fa = CapitalisationService._fixed_asset_account(organisation, asset)
        acc_dep = AccountingService._get_account_by_code(organisation, '1510')
        gl_disposal = AccountingService._get_or_create_account(
            organisation, '4200', 'Gain/Loss on Disposal of Assets', AccountType.REVENUE
        )
        if not fa or not acc_dep:
            raise ValueError("Fixed Asset / Accumulated Depreciation account missing")

        lines = []
        if proceeds > 0:
            role = {'cash': 'cash_account', 'receivable': 'accounts_receivable'}.get(
                proceeds_funding, 'bank_account'
            )
            lines.append((AccountMappingService.resolve(organisation, role), proceeds, zero))
        if accum > 0:
            lines.append((acc_dep, accum, zero))     # DR clear accumulated depreciation
        lines.append((fa, zero, gross))              # CR remove cost
        if gain > 0:
            lines.append((gl_disposal, zero, gain))  # CR gain on disposal (income)
        elif gain < 0:
            lines.append((gl_disposal, -gain, zero)) # DR loss on disposal

        entry = AccountingService.post_journal_entry(
            organisation,
            description=f"Asset disposal — {asset.asset_code} {asset.name}".strip(' —'),
            entry_date=disposal_date, lines=lines, created_by=created_by,
            ref='FA-DISP', source_type='asset_disposal', source_ref=f"asset:{asset.pk}",
        )
        FixedAsset.objects.filter(pk=asset.pk).update(
            disposal_date=disposal_date, disposal_amount=proceeds, is_active=False
        )
        asset.disposal_date = disposal_date
        asset.disposal_amount = proceeds
        asset.is_active = False
        return {'entry': entry, 'gain_loss': gain, 'net_book_value': nbv, 'proceeds': proceeds}

    @staticmethod
    @transaction.atomic
    def transfer_asset(organisation, asset, to_location=None, to_cost_centre=None,
                       to_asset_type=None, transfer_date=None, reference='', notes='', created_by=None):
        """Record an asset transfer (location / cost-centre / asset type) and update the
        asset. Pure sub-ledger reclassification — no GL cost/depreciation change.
        Transferring to a new asset type is how the depreciation rules change going
        forward (the type supplies the method and GL accounts)."""
        from django.utils import timezone as _tz
        from .models import AssetTransfer
        transfer_date = (AccountingService._coerce_date(transfer_date)
                         if transfer_date else _tz.localdate())
        AccountingService.assert_period_open(organisation, transfer_date, created_by, source='asset_transfer')
        xfer = AssetTransfer.objects.create(
            organisation=organisation, asset=asset, transfer_date=transfer_date,
            from_location=asset.location, to_location=to_location,
            from_cost_centre=asset.cost_centre or '', to_cost_centre=to_cost_centre or '',
            from_asset_type=asset.asset_type, to_asset_type=to_asset_type,
            reference=reference or '', notes=notes or '',
        )
        fields = []
        if to_location is not None:
            asset.location = to_location; fields.append('location')
        if to_cost_centre is not None:
            asset.cost_centre = to_cost_centre or ''; fields.append('cost_centre')
        if to_asset_type is not None:
            asset.asset_type = to_asset_type; fields.append('asset_type')
        if fields:
            asset.save(update_fields=fields)
        return xfer

    @staticmethod
    @transaction.atomic
    def revalue_asset(organisation, asset, new_value, revaluation_date=None,
                      reference='', notes='', created_by=None):
        """
        IAS 16 revaluation (elimination method), GATED behind the org flag
        fixed_asset_revaluation_enabled (SME default is the cost model). Upward surplus
        → 3200 Revaluation Surplus (equity); downward deficit → 6800 Revaluation Loss
        (P&L). Restates the asset to the new carrying amount and resets accumulated
        depreciation so future depreciation runs on the revalued amount.

        Deferred tax on the surplus (IAS 12) and the non-taxability of the surplus are
        handled by the gated tax track — not here.
        """
        if not getattr(organisation, 'fixed_asset_revaluation_enabled', False):
            raise ValueError(
                "Revaluation is not enabled for this organisation. The SME default is "
                "the cost model; enabling revaluation requires practitioner sign-off."
            )
        from django.utils import timezone as _tz
        from .models import AssetRevaluation, DepreciationEntry
        zero = Decimal('0')
        revaluation_date = (AccountingService._coerce_date(revaluation_date)
                            if revaluation_date else _tz.localdate())
        AccountingService.assert_period_open(organisation, revaluation_date, created_by, source='asset_revaluation')
        new_value = Decimal(str(new_value))
        gross = Decimal(str(asset.purchase_cost or 0))
        accum = Decimal(str(asset.accumulated_depreciation or 0))
        nbv = gross - accum
        surplus = new_value - nbv

        fa = CapitalisationService._fixed_asset_account(organisation, asset)
        acc_dep = AccountingService._get_account_by_code(organisation, '1510')
        surplus_acct = AccountingService._get_or_create_account(
            organisation, '3200', 'Revaluation Surplus', AccountType.EQUITY
        )
        loss_acct = AccountingService._get_or_create_account(
            organisation, '6800', 'Revaluation Loss', AccountType.EXPENSE
        )
        if not fa or not acc_dep:
            raise ValueError("Fixed Asset / Accumulated Depreciation account missing")

        lines = []
        if accum > 0:
            lines.append((acc_dep, accum, zero))   # DR clear the contra
        delta = new_value - gross
        if delta > 0:
            lines.append((fa, delta, zero))
        elif delta < 0:
            lines.append((fa, zero, -delta))
        if surplus > 0:
            lines.append((surplus_acct, zero, surplus))   # CR equity
        elif surplus < 0:
            lines.append((loss_acct, -surplus, zero))      # DR P&L loss

        entry = AccountingService.post_journal_entry(
            organisation,
            description=f"Revaluation — {asset.asset_code} {asset.name}".strip(' —'),
            entry_date=revaluation_date, lines=lines, created_by=created_by,
            ref='FA-REVAL', source_type='asset_revaluation', source_ref=f"asset:{asset.pk}-{revaluation_date}",
        )
        # Restate the register: cost = new carrying amount, accumulated dep reset to 0
        # (elimination) via an offsetting entry so the property nets correctly.
        if accum > 0:
            DepreciationEntry.objects.create(
                organisation=organisation, asset=asset,
                period_year=revaluation_date.year, period_month=revaluation_date.month,
                depreciation_amount=-accum, accumulated_to_date=zero, net_book_value=new_value,
            )
        FixedAsset.objects.filter(pk=asset.pk).update(purchase_cost=new_value)
        asset.purchase_cost = new_value
        AssetRevaluation.objects.create(
            organisation=organisation, asset=asset, revaluation_date=revaluation_date,
            previous_carrying_amount=nbv, new_carrying_amount=new_value, surplus=surplus,
            reference=reference or '', notes=notes or '',
        )
        return {'entry': entry, 'surplus': surplus, 'previous_carrying_amount': nbv,
                'new_carrying_amount': new_value}

    # ── Reports ────────────────────────────────────────────────────────────────
    @staticmethod
    def _asset_figures(asset):
        gross = Decimal(str(asset.purchase_cost or 0))
        accum = Decimal(str(asset.accumulated_depreciation or 0))
        return gross, accum, gross - accum

    @staticmethod
    def asset_register_report(organisation):
        """Full asset register: every active asset with cost / accumulated
        depreciation / NBV, plus totals that tie to GL 1500/1510."""
        zero = Decimal('0')
        rows = []
        tc = ta = tn = zero
        assets = FixedAsset.objects.filter(
            organisation=organisation, is_active=True, disposal_date__isnull=True
        ).select_related('location').order_by('asset_code')
        for a in assets:
            gross, accum, nbv = CapitalisationService._asset_figures(a)
            tc += gross; ta += accum; tn += nbv
            rows.append({
                'id': str(a.id), 'asset_code': a.asset_code, 'name': a.name,
                'category': a.category, 'location': a.location.name if a.location else '',
                'purchase_date': str(a.purchase_date), 'cost': gross,
                'accumulated_depreciation': accum, 'net_book_value': nbv,
                'method': a.depreciation_method,
            })
        return {'rows': rows, 'totals': {'cost': tc, 'accumulated_depreciation': ta, 'net_book_value': tn}}

    @staticmethod
    def assets_by_category(organisation):
        zero = Decimal('0')
        groups = {}
        assets = FixedAsset.objects.filter(
            organisation=organisation, is_active=True, disposal_date__isnull=True
        )
        for a in assets:
            gross, accum, nbv = CapitalisationService._asset_figures(a)
            g = groups.setdefault(a.category or 'other',
                                  {'category': a.category or 'other', 'count': 0,
                                   'cost': zero, 'accumulated_depreciation': zero, 'net_book_value': zero})
            g['count'] += 1; g['cost'] += gross
            g['accumulated_depreciation'] += accum; g['net_book_value'] += nbv
        return {'groups': list(groups.values())}

    @staticmethod
    def assets_by_location(organisation):
        zero = Decimal('0')
        groups = {}
        assets = FixedAsset.objects.filter(
            organisation=organisation, is_active=True, disposal_date__isnull=True
        ).select_related('location')
        for a in assets:
            key = a.location.name if a.location else 'Unassigned'
            gross, accum, nbv = CapitalisationService._asset_figures(a)
            g = groups.setdefault(key, {'location': key, 'count': 0, 'cost': zero,
                                        'accumulated_depreciation': zero, 'net_book_value': zero})
            g['count'] += 1; g['cost'] += gross
            g['accumulated_depreciation'] += accum; g['net_book_value'] += nbv
        return {'groups': list(groups.values())}

    @staticmethod
    def transfer_report(organisation, date_from=None, date_to=None):
        from .models import AssetTransfer
        qs = AssetTransfer.objects.filter(organisation=organisation).select_related(
            'asset', 'from_location', 'to_location'
        )
        if date_from:
            qs = qs.filter(transfer_date__gte=date_from)
        if date_to:
            qs = qs.filter(transfer_date__lte=date_to)
        rows = [{
            'id': str(t.id), 'asset_code': t.asset.asset_code, 'asset_name': t.asset.name,
            'transfer_date': str(t.transfer_date),
            'from_location': t.from_location.name if t.from_location else '',
            'to_location': t.to_location.name if t.to_location else '',
            'from_cost_centre': t.from_cost_centre, 'to_cost_centre': t.to_cost_centre,
            'reference': t.reference,
        } for t in qs.order_by('-transfer_date')]
        return {'rows': rows}

    @staticmethod
    def depreciation_schedule(organisation, asset, forecast=False):
        """Posted depreciation history for an asset, optionally extended with a
        compute-only forward PROJECTION to end of life (never posts, never writes)."""
        zero = Decimal('0')
        actual = [{
            'period': f"{e.period_year}-{e.period_month:02d}", 'type': 'actual',
            'depreciation': e.depreciation_amount, 'accumulated': e.accumulated_to_date,
            'net_book_value': e.net_book_value,
        } for e in asset.ordered_entries]

        projected = []
        if forecast and asset.depreciation_method in (FixedAsset.SL, FixedAsset.RB):
            accum = Decimal(str(asset.accumulated_depreciation or 0))
            gross = Decimal(str(asset.purchase_cost or 0))
            residual = Decimal(str(asset.residual_value or 0))
            # Start from the period after the last actual entry.
            entries = list(asset.ordered_entries)
            if entries:
                y, mo = entries[-1].period_year, entries[-1].period_month
                y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
            else:
                y, mo = asset.purchase_date.year, asset.purchase_date.month
            guard = asset.useful_life_years * 12 + 24
            while guard > 0:
                guard -= 1
                nbv = gross - accum
                remaining = nbv - residual
                if remaining <= Decimal('0.01'):
                    break
                dep = AccountingService._period_depreciation(asset, y, mo, accum, nbv, remaining)
                dep = min(dep, remaining)
                if dep <= 0:
                    break
                accum += dep
                projected.append({
                    'period': f"{y}-{mo:02d}", 'type': 'projected',
                    'depreciation': dep, 'accumulated': accum, 'net_book_value': gross - accum,
                })
                y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        return {
            'asset_code': asset.asset_code, 'name': asset.name,
            'schedule': actual + projected,
            'disclaimer': 'Projected rows are estimates (management accounts) — not posted to the ledger and not financial/tax advice.',
        }

    @staticmethod
    def disposal_report(organisation, date_from=None, date_to=None):
        """Disposed assets with cost, accumulated depreciation, NBV, proceeds and
        gain/loss on disposal."""
        zero = Decimal('0')
        qs = FixedAsset.objects.filter(organisation=organisation, disposal_date__isnull=False)
        if date_from:
            qs = qs.filter(disposal_date__gte=date_from)
        if date_to:
            qs = qs.filter(disposal_date__lte=date_to)
        rows = []
        total_proceeds = total_nbv = total_gain = zero
        for a in qs.order_by('-disposal_date'):
            gross = Decimal(str(a.purchase_cost or 0))
            accum = Decimal(str(a.accumulated_depreciation or 0))
            nbv = gross - accum
            proceeds = Decimal(str(a.disposal_amount or 0))
            gain = proceeds - nbv
            total_proceeds += proceeds; total_nbv += nbv; total_gain += gain
            rows.append({
                'id': str(a.id), 'asset_code': a.asset_code, 'name': a.name,
                'category': a.category, 'disposal_date': str(a.disposal_date),
                'cost': gross, 'accumulated_depreciation': accum, 'net_book_value': nbv,
                'proceeds': proceeds, 'gain_loss': gain,
            })
        return {
            'rows': rows,
            'totals': {'proceeds': total_proceeds, 'net_book_value': total_nbv, 'gain_loss': total_gain},
        }


class ReconciliationMatchingService:
    """
    Deterministic bank-reconciliation matcher — the reliable, offline, auditable path.

    Matches imported bank-statement lines to posted book journal lines on the
    reconciliation account by EXACT amount (+ direction), within a date tolerance, and
    prefers a reference hit. One-to-one (a book line is used once). Exact amount + same
    date (or a reference match) is auto-confirmed and the bank line marked cleared;
    weaker (still exact-amount) matches are proposed for review. Everything it produces
    is an ordinary AIReconMatch row, so the existing confirm / post-to-GL UI works
    unchanged. No external service, no waiting — the AI pass is reserved only for the
    lines this can't match.
    """

    DATE_TOLERANCE_DAYS = 4

    # Account codes / sub-types that represent real cash-at-bank style accounts —
    # the only things a bank statement can be reconciled against. Used to keep the
    # account picker from offering Inventory, Fixed Assets, Accumulated Depreciation
    # and friends as reconciliation targets.
    BANKABLE_CODES = {'1001', '1002'}
    BANKABLE_SUB_TYPES = {'bank', 'cash', 'credit card', 'mobile money'}

    @staticmethod
    def is_bankable_account(account) -> bool:
        """True if `account` is a cash/bank style account.

        Deliberately INCLUSIVE: the seeded chart assigns account_group='Asset' to
        every asset (including 1001/1002), and only a user who re-classifies an
        account through the COA screen ever gets 'Cash & Cash Equivalent'. Matching
        on group alone would therefore hide the bank accounts of almost every
        organisation and leave the picker empty.
        """
        if account.account_group == 'Cash & Cash Equivalent':
            return True
        if account.code in ReconciliationMatchingService.BANKABLE_CODES:
            return True
        sub = getattr(account, 'sub_type', None)
        if sub and (sub.name or '').strip().lower() in ReconciliationMatchingService.BANKABLE_SUB_TYPES:
            return True
        return False

    @staticmethod
    def compute_book_balance(reconciliation):
        """The account's GL balance as at period_end — what the books say the bank
        holds, to be compared against the statement's closing balance.

        Cumulative from inception (a bank balance is a running total, not a period
        movement) and posted entries only.
        """
        from django.db.models import Sum
        from .models import JournalLine
        agg = JournalLine.objects.filter(
            journal_entry__organisation=reconciliation.organisation,
            journal_entry__status='posted',
            journal_entry__entry_date__lte=reconciliation.period_end,
            account=reconciliation.account,
        ).aggregate(d=Sum('debit'), c=Sum('credit'))
        debits = agg['d'] or Decimal('0')
        credits = agg['c'] or Decimal('0')
        # Bank/cash accounts are debit-normal: a debit is money in.
        return debits - credits

    @staticmethod
    def refresh_book_balance(reconciliation, force=False):
        """Recompute and store book_balance. Frozen once the reconciliation is
        completed so a signed-off record keeps the figure it was agreed against."""
        if reconciliation.is_reconciled and not force:
            return reconciliation.book_balance
        value = ReconciliationMatchingService.compute_book_balance(reconciliation)
        if reconciliation.book_balance != value:
            reconciliation.book_balance = value
            reconciliation.save(update_fields=['book_balance'])
        return value

    @staticmethod
    @transaction.atomic
    def populate_from_ledger(reconciliation, include_earlier=False):
        """Bring the account's posted book entries into the reconciliation as lines.

        This is how Sage One/50/200 actually work: you tick off the transactions you
        have already recorded, and importing a statement file is an optional
        accelerant rather than the only way in. Rows created here carry the
        journal_line FK (the field the schema always had but nothing ever used),
        which is what distinguishes them from imported statement lines everywhere
        else — see the journal_line__isnull=True guards in the matchers.

        Idempotent: safe to call repeatedly. Skips journal lines that are already
        represented, journal lines already tied to a CONFIRMED statement match, and
        journal lines an imported statement line already stands for — so a
        transaction can never be counted twice in the cleared total.
        """
        from collections import Counter
        from .models import AIReconMatch, BankReconciliationLine, JournalLine

        org = reconciliation.organisation
        already = set(
            reconciliation.lines.filter(journal_line__isnull=False)
            .values_list('journal_line_id', flat=True)
        )
        # A book entry already matched to an imported statement line is accounted for
        # by that line — adding it again would double-count it in the cleared total.
        confirmed = set(
            AIReconMatch.objects.filter(
                reconciliation=reconciliation, status='confirmed', book_line__isnull=False,
            ).values_list('book_line_id', flat=True)
        )
        # …and so is a book entry an UNMATCHED statement line already stands for.
        # Importing a statement and then loading the ledger would otherwise bring
        # both sides of the same transaction into one list and silently double the
        # cleared total — the exact "unbalanced for no visible reason" trap this
        # module exists to remove. Matched as a multiset on date + signed amount so
        # a genuine same-day, same-value repeat still comes through.
        statement_amounts = Counter(
            (l.transaction_date, Decimal(str(l.amount)))
            for l in reconciliation.lines.filter(journal_line__isnull=True)
        )
        book = JournalLine.objects.filter(
            journal_entry__organisation=org,
            journal_entry__status='posted',
            account=reconciliation.account,
            journal_entry__entry_date__lte=reconciliation.period_end,
        ).select_related('journal_entry')
        if not include_earlier:
            book = book.filter(journal_entry__entry_date__gte=reconciliation.period_start)

        created = 0
        covered_by_statement = 0
        for jl in book:
            if jl.id in already or jl.id in confirmed:
                continue
            je = jl.journal_entry
            key = (je.entry_date, ReconciliationMatchingService._book_signed(jl))
            if statement_amounts.get(key, 0) > 0:
                statement_amounts[key] -= 1
                covered_by_statement += 1
                continue
            BankReconciliationLine.objects.create(
                organisation=org,
                reconciliation=reconciliation,
                journal_line=jl,
                description=(jl.description or je.description or 'Ledger entry')[:500],
                transaction_date=je.entry_date,
                # Mirror the statement sign convention: positive = money in.
                amount=ReconciliationMatchingService._book_signed(jl),
                reference=(je.reference or '')[:100],
                is_cleared=False,
            )
            created += 1
        return {
            'created': created,
            'skipped': len(already) + len(confirmed),
            'covered_by_statement': covered_by_statement,
        }

    @staticmethod
    def _book_signed(jl):
        # On an asset/bank account, a debit is money IN, a credit is money OUT — mirror
        # the bank statement's signed amount (positive = inflow/deposit).
        return Decimal(str(jl.debit)) - Decimal(str(jl.credit))

    @staticmethod
    def _desc(jl):
        """Searchable text for a book line — its own note plus the entry description and
        reference (where a payment/invoice reference usually lives)."""
        je = jl.journal_entry
        return ' '.join([
            jl.description or '', je.description or '', je.reference or '',
        ]).lower()

    @staticmethod
    @transaction.atomic
    def deterministic_match(reconciliation, date_tolerance_days=None):
        from datetime import timedelta
        from .models import AIReconMatch, JournalLine

        tol = date_tolerance_days if date_tolerance_days is not None else \
            ReconciliationMatchingService.DATE_TOLERANCE_DAYS
        org = reconciliation.organisation

        # Drop prior unconfirmed proposals so re-running is clean; keep confirmed ones.
        AIReconMatch.objects.filter(reconciliation=reconciliation, status='proposed').delete()

        # journal_line__isnull=True is essential: a reconciliation may also hold
        # LEDGER-DERIVED lines (rows that already point at a book entry). Those are
        # the book side of the reconciliation, not statement lines — feeding them
        # back in would have the matcher pair book entries against themselves.
        bank_lines = list(reconciliation.lines.filter(is_cleared=False, journal_line__isnull=True))
        start = reconciliation.period_start - timedelta(days=tol)
        end = reconciliation.period_end + timedelta(days=tol)
        book = list(
            JournalLine.objects.filter(
                journal_entry__organisation=org, journal_entry__status='posted',
                account=reconciliation.account,
                journal_entry__entry_date__gte=start, journal_entry__entry_date__lte=end,
            ).select_related('journal_entry')
        )
        # Exclude book lines already reconciled in ANY confirmed match for this org — a
        # bank transaction must not be reconciled twice.
        already = set(
            AIReconMatch.objects.filter(
                organisation=org, status='confirmed', book_line__isnull=False
            ).values_list('book_line_id', flat=True)
        )
        book = [jl for jl in book if jl.id not in already]

        summary = {'matched': 0, 'unmatched_bank': 0,
                   'bank_lines': len(bank_lines), 'book_lines': len(book)}
        used = set()

        def _mark_unmatched(bank_line):
            summary['unmatched_bank'] += 1
            # Surface the unmatched line in the UI (mirrors the AI flow) so it never
            # silently reads as "all lines matched".
            AIReconMatch.objects.create(
                organisation=org, reconciliation=reconciliation, bank_line=bank_line,
                book_line=None, confidence=0.0, match_type='uncertain', status='proposed',
                ai_advice='No matching book entry found — record it in the ledger or match manually.',
            )

        for bl in bank_lines:
            b_amt = Decimal(str(bl.amount))
            # Exact signed amount first, then abs amount with the same direction.
            cands = [jl for jl in book if jl.id not in used
                     and ReconciliationMatchingService._book_signed(jl) == b_amt]
            if not cands:
                cands = [jl for jl in book if jl.id not in used
                         and abs(ReconciliationMatchingService._book_signed(jl)) == abs(b_amt)
                         and ((ReconciliationMatchingService._book_signed(jl) >= 0) == (b_amt >= 0))]
            if not cands:
                _mark_unmatched(bl)
                continue

            def _score(jl):
                dd = abs((jl.journal_entry.entry_date - bl.transaction_date).days)
                ref_hit = bool(bl.reference) and bl.reference.lower() in ReconciliationMatchingService._desc(jl)
                return (dd, 0 if ref_hit else 1)

            cands.sort(key=_score)
            best = cands[0]
            dd = abs((best.journal_entry.entry_date - bl.transaction_date).days)
            if dd > tol:
                _mark_unmatched(bl)
                continue

            used.add(best.id)
            ref_hit = bool(bl.reference) and bl.reference.lower() in ReconciliationMatchingService._desc(best)
            if dd == 0 or ref_hit:
                confidence = Decimal('1.0')   # exact amount, same day (or reference hit)
            elif dd <= 1:
                confidence = Decimal('0.97')
            else:
                confidence = Decimal('0.90')

            # Propose for the user to review/confirm — deterministic and auditable, but
            # never silently clears the ledger. Confirming posts it via the existing flow.
            AIReconMatch.objects.create(
                organisation=org, reconciliation=reconciliation, bank_line=bl, book_line=best,
                confidence=float(confidence), match_type='exact', status='proposed',
                ai_reasoning=(
                    f"Exact amount {b_amt}, date diff {dd}d"
                    + (", reference match" if ref_hit else "")
                ),
            )
            summary['matched'] += 1

        return summary


class ReconciliationCheckService:
    """
    The rules a bank reconciliation must pass before it can be completed:

    1. With a statement (imported or hand-added lines): opening balance plus all
       statement lines equals the closing balance.
    2. Every statement line is matched to a book entry of the same signed amount.
    3. Book balance at period end, less book deposits not on the statement, plus
       book payments not on it, equals the statement closing balance (this
       includes items still outstanding from earlier periods).
    """

    TOLERANCE = Decimal('0.01')
    # A book entry may be dated this many days after the statement line it pairs with.
    BOOKED_LATE_DAYS = 7

    @staticmethod
    def previous_completed(recon):
        from .models import BankReconciliation
        return BankReconciliation.objects.filter(
            organisation=recon.organisation, account=recon.account, is_reconciled=True,
            period_end__lt=recon.period_end,
        ).exclude(pk=recon.pk).order_by('-period_end', '-reconciled_at').first()

    @staticmethod
    def check(recon, cleared_ids=None) -> dict:
        """Evaluate without writing. `cleared_ids` are the ticks on screen; the
        saved ticks are used when it is None."""
        from datetime import timedelta
        from .models import AIReconMatch, JournalLine

        zero = Decimal('0')
        cls = ReconciliationCheckService
        signed = ReconciliationMatchingService._book_signed
        lines = list(recon.lines.all())
        ticked = ({str(i) for i in cleared_ids} if cleared_ids is not None
                  else {str(l.id) for l in lines if l.is_cleared})
        statement = [l for l in lines if l.journal_line_id is None]
        sheet = [l for l in lines if l.journal_line_id is not None]

        previous = cls.previous_completed(recon)
        opening = previous.statement_closing_balance if previous else recon.statement_opening_balance
        closing = recon.statement_closing_balance

        book = {
            jl.id: jl for jl in JournalLine.objects.filter(
                journal_entry__organisation=recon.organisation,
                journal_entry__status='posted', journal_entry__is_deleted=False,
                journal_entry__entry_date__lte=recon.period_end + timedelta(days=cls.BOOKED_LATE_DAYS),
                account=recon.account,
            ).select_related('journal_entry')
        }
        in_period = {i for i, jl in book.items() if jl.journal_entry.entry_date <= recon.period_end}
        on_sheet = {l.journal_line_id for l in sheet}
        ticked_sheet = {l.journal_line_id for l in sheet if str(l.id) in ticked}

        # `pool`: book entries not yet on any earlier statement.
        if previous is None:
            # Nothing reconciled before: entries older than the period are what the
            # opening balance is made of, unless the user lists them on the sheet.
            pool = set(book)
            may_be_outstanding = {
                i for i in in_period
                if book[i].journal_entry.entry_date >= recon.period_start or i in on_sheet
            }
        else:
            if previous.outstanding_line_ids is None:
                carried = set(previous.lines.filter(is_cleared=False, journal_line__isnull=False)
                              .values_list('journal_line_id', flat=True))
            else:
                carried = {i for i in book if str(i) in set(previous.outstanding_line_ids)}
            pool = {
                i for i, jl in book.items()
                if i in carried
                or jl.journal_entry.entry_date > previous.period_end
                or (previous.reconciled_at and jl.journal_entry.created_at > previous.reconciled_at)
            }
            may_be_outstanding = pool & in_period

        used, matched, unmatched = set(), {}, []

        def _take(line, jl_id):
            jl = book.get(jl_id)
            if jl is None or jl_id in used or jl_id not in pool or signed(jl) != line.amount:
                return False
            used.add(jl_id)
            matched[line.id] = jl_id
            return True

        confirmed = dict(AIReconMatch.objects.filter(
            reconciliation=recon, status='confirmed', book_line__isnull=False,
        ).values_list('bank_line_id', 'book_line_id'))
        recorded = dict(
            (ref, i) for ref, i in JournalLine.objects.filter(
                journal_entry__organisation=recon.organisation, journal_entry__status='posted',
                journal_entry__source_type='bank_recon',
                journal_entry__source_ref__in=[str(l.id) for l in statement],
                account=recon.account,
            ).values_list('journal_entry__source_ref', 'id')
        )
        # Explicit links first, so a tick cannot take an entry another line was matched to.
        for line in statement:
            if line.id in confirmed:
                _take(line, confirmed[line.id])
            elif str(line.id) in recorded:
                _take(line, recorded[str(line.id)])
        for line in statement:
            if line.id in matched:
                continue
            if str(line.id) in ticked:
                latest = line.transaction_date + timedelta(days=cls.BOOKED_LATE_DAYS)
                options = sorted(
                    (i for i in pool - used
                     if signed(book[i]) == line.amount and book[i].journal_entry.entry_date <= latest),
                    key=lambda i: (i not in ticked_sheet,
                                   abs((book[i].journal_entry.entry_date - line.transaction_date).days),
                                   str(i)))
                if options and _take(line, options[0]):
                    continue
            unmatched.append(line)

        on_statement = used | (ticked_sheet & pool)
        outstanding = sorted(
            (book[i] for i in may_be_outstanding - on_statement),
            key=lambda jl: (jl.journal_entry.entry_date, str(jl.id)))
        deposits = sum((signed(j) for j in outstanding if signed(j) > 0), zero)
        payments = -sum((signed(j) for j in outstanding if signed(j) < 0), zero)

        book_balance = ReconciliationMatchingService.compute_book_balance(recon)
        adjusted = book_balance - deposits + payments
        book_difference = closing - adjusted
        statement_total = sum((l.amount for l in statement), zero)
        statement_difference = None
        if statement and opening is not None:
            statement_difference = closing - (opening + statement_total)

        problems, difference = [], book_difference
        overlaps = recon.__class__.objects.filter(
            organisation=recon.organisation, account=recon.account, is_reconciled=True,
            period_end__gte=recon.period_start, period_start__lte=recon.period_end,
        ).exclude(pk=recon.pk).exists()
        if overlaps:
            problems.append('This period overlaps a completed reconciliation of the same account.')
        if opening is None:
            problems.append('Enter the opening balance on the bank statement.')
        if statement_difference is not None and abs(statement_difference) >= cls.TOLERANCE:
            difference = statement_difference
            problems.append(
                f'Opening balance plus the statement lines is {opening + statement_total:,.2f}, but the '
                f'closing balance is {closing:,.2f} (difference {statement_difference:,.2f}).')
        if unmatched:
            problems.append(
                f'{len(unmatched)} statement line(s) are not matched. Record each in your books, '
                f'then match or tick it.')
        if abs(book_difference) >= cls.TOLERANCE:
            problems.append(
                f'Your books, adjusted for items not on the statement, show {adjusted:,.2f}, but the '
                f'statement closes at {closing:,.2f} (difference {book_difference:,.2f}).')

        def _money(v):
            return None if v is None else str(Decimal(v).quantize(Decimal('0.01')))

        return {
            'ok': not problems,
            'problems': problems,
            'has_statement': bool(statement),
            'opening_balance': _money(opening),
            'opening_is_carried': previous is not None,
            'statement_lines_total': _money(statement_total),
            'statement_closing_balance': _money(closing),
            'book_balance': _money(book_balance),
            'outstanding_deposits': _money(deposits),
            'outstanding_payments': _money(payments),
            'adjusted_book_balance': _money(adjusted),
            'difference': _money(difference),
            'offending_lines': [{
                'id': str(l.id), 'transaction_date': l.transaction_date.isoformat(),
                'description': l.description, 'amount': _money(l.amount),
            } for l in unmatched],
            'outstanding_count': len(outstanding),
            'outstanding_items': [{
                'id': str(j.id), 'transaction_date': j.journal_entry.entry_date.isoformat(),
                'description': j.description or j.journal_entry.description,
                'reference': j.journal_entry.reference, 'amount': _money(signed(j)),
            } for j in outstanding[:100]],
            # for completion only
            '_opening': opening,
            '_outstanding_ids': [str(j.id) for j in outstanding],
            '_matched_line_ids': list(matched),
        }
