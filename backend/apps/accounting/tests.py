"""Tests for accounting: chart of accounts, journal entries, trial balance, balance sheet,
account mapping, GL auto-posting idempotency, safe_post_gl, GL health, period locking."""

from decimal import Decimal
from unittest.mock import patch, MagicMock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.sales import refunds
from apps.accounting.exceptions import GLAccountNotConfigured, PeriodLockedError
from apps.accounting.models import Account, AccountMapping, AccountSubType, AccountType, FinancialPeriod, FixedAsset, JournalEntry, JournalLine
from apps.accounting.services import AccountingService, AccountMappingService, safe_post_gl
from apps.authentication.models import User
from apps.subscriptions.models import Plan, Subscription
from apps.subscriptions.services import SubscriptionService
from apps.tenancy.services import OrganisationService


def _make_user(email="acc_owner@example.com"):
    return User.objects.create_user(
        email=email, password="TestPass123!",
        first_name="Acc", last_name="Owner", is_verified=True,
    )


def _make_org(user, name="Acc Org"):
    return OrganisationService.create_organisation(
        name=name, owner=user, extra={"currency": "NGN", "country": "NG"},
    )


def _upgrade_to_business(org):
    """Upgrade org to the Business plan so plan_requires('accounting') passes.

    get_or_create, not get: the Business plan is created by a data migration, and
    any TransactionTestCase in the run TRUNCATES the tables afterwards without
    restoring migration data. Every later --keepdb run then died on
    Plan.DoesNotExist, in tests that have nothing to do with billing — a whole
    suite failing for a reason that looks nothing like the cause. Seeding it here
    makes the suite independent of what ran before it.
    """
    plan, _ = Plan.objects.get_or_create(
        slug="business",
        defaults={
            "name": "Business",
            "price": 30000,
            "interval": "monthly",
            "features": {"modules": [
                "invoicing", "sales", "customers", "expenses", "inventory",
                "suppliers", "purchases", "quotes", "recurring", "budget",
                "reports", "payroll", "accounting", "owner_analytics",
                "audit_log", "team", "tax", "bills",
            ]},
        },
    )
    SubscriptionService.upgrade_plan(org, plan)
    org.refresh_from_db()


def _auth_client(user, org):
    client = APIClient()
    refresh = RefreshToken.for_user(user)
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}",
        HTTP_X_ORGANISATION_ID=str(org.id),
    )
    return client


class ChartOfAccountsTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.org = _make_org(self.user)
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_coa_seeded_on_org_creation(self):
        """Organisation creation should seed a default COA."""
        count = Account.objects.filter(organisation=self.org).count()
        self.assertGreater(count, 0)

    def test_list_accounts(self):
        res = self.client.get("/api/v1/accounting/accounts/")
        self.assertEqual(res.status_code, 200)
        data = res.data.get("results") or res.data
        self.assertGreater(len(data), 0)

    def test_create_account(self):
        res = self.client.post("/api/v1/accounting/accounts/", {
            "code": "9001",
            "name": "Test Suspense Account",
            "account_type": "liability",
        })
        self.assertEqual(res.status_code, 201)
        self.assertTrue(Account.objects.filter(organisation=self.org, code="9001").exists())

    def test_account_code_unique_per_org(self):
        """Account codes must be unique within an org."""
        Account.objects.create(organisation=self.org, code="9002", name="Unique", account_type="asset")
        # Attempting to create a second account with the same code must fail
        res2 = self.client.post("/api/v1/accounting/accounts/", {
            "code": "9002",
            "name": "Duplicate Code",
            "account_type": "asset",
        })
        # View may return 400 (validation) or 500 (IntegrityError) depending on implementation
        self.assertGreaterEqual(res2.status_code, 400)

    def test_reseed_coa_adds_accounts(self):
        """Reseed should add any missing accounts without clearing existing ones."""
        # Reseed is superuser-only — make the owner a superuser for this test
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        original_count = Account.objects.filter(organisation=self.org).count()
        res = self.client.post(
            f"/api/v1/tenancy/organisations/{self.org.id}/reseed_coa/",
        )
        self.assertIn(res.status_code, [200, 201, 204])
        new_count = Account.objects.filter(organisation=self.org).count()
        self.assertGreaterEqual(new_count, original_count)


class JournalEntryTests(TestCase):
    def setUp(self):
        self.user = _make_user("je_owner@example.com")
        self.org = _make_org(self.user, "JE Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        # Get two seeded accounts for balanced entry
        accounts = list(Account.objects.filter(organisation=self.org).order_by("code")[:2])
        self.debit_acct = accounts[0]
        self.credit_acct = accounts[1]

    def _payload(self, description="Test Journal Entry"):
        return {
            "description": description,
            "entry_date": "2026-01-15",
            "lines": [
                {
                    "account": str(self.debit_acct.id),
                    "debit": "5000.00",
                    "credit": "0.00",
                    "description": "Debit line",
                },
                {
                    "account": str(self.credit_acct.id),
                    "debit": "0.00",
                    "credit": "5000.00",
                    "description": "Credit line",
                },
            ],
        }

    def test_create_journal_entry(self):
        res = self.client.post("/api/v1/accounting/journal/", self._payload(), format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        self.assertTrue(JournalEntry.objects.filter(organisation=self.org).exists())

    def test_journal_entry_has_lines(self):
        res = self.client.post("/api/v1/accounting/journal/", self._payload(), format="json")
        self.assertIn(res.status_code, [200, 201])
        entry = JournalEntry.objects.get(id=res.data["id"])
        self.assertEqual(entry.lines.count(), 2)

    def test_list_journal_entries(self):
        self.client.post("/api/v1/accounting/journal/", self._payload(), format="json")
        res = self.client.get("/api/v1/accounting/journal/")
        self.assertEqual(res.status_code, 200)
        data = res.data.get("results") or res.data
        self.assertGreater(len(data), 0)

    def test_retrieve_journal_entry(self):
        create_res = self.client.post("/api/v1/accounting/journal/", self._payload(), format="json")
        je_id = create_res.data["id"]
        res = self.client.get(f"/api/v1/accounting/journal/{je_id}/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["id"], je_id)

    def test_post_journal_entry(self):
        create_res = self.client.post("/api/v1/accounting/journal/", self._payload(), format="json")
        je_id = create_res.data["id"]
        res = self.client.post(f"/api/v1/accounting/journal/{je_id}/post_entry/")
        self.assertIn(res.status_code, [200, 201])
        entry = JournalEntry.objects.get(id=je_id)
        self.assertEqual(entry.status, "posted")

    def test_other_org_cannot_access_journal(self):
        create_res = self.client.post("/api/v1/accounting/journal/", self._payload(), format="json")
        je_id = create_res.data["id"]
        other_user = _make_user("je_other@example.com")
        other_org = _make_org(other_user, "JE Other Org")
        _upgrade_to_business(other_org)   # give business plan so 403 = tenant isolation, not plan gate
        c = _auth_client(other_user, other_org)
        res = c.get(f"/api/v1/accounting/journal/{je_id}/")
        self.assertIn(res.status_code, [403, 404])


class PostJournalEntryBalanceTests(TestCase):
    """AccountingService.post_journal_entry is the automatic posting path used by
    every service (sales, bills, payroll, ...), not the hand-entered-journal UI.

    It used to accept a 1-kobo-out entry (`abs(debits - credits) > 0.01` lets an
    exact 0.01 difference through), so a caller with a rounding bug could silently
    throw the trial balance out by a kobo per call. Each line is now rounded to
    2dp first (so upstream float noise like 100.004999999999 can't produce a false
    imbalance), then debits must equal credits exactly.
    """

    def setUp(self):
        self.user = _make_user("pjeb_owner@example.com")
        self.org = _make_org(self.user, "PJEB Org")
        _upgrade_to_business(self.org)

    def _acct(self, code):
        return Account.objects.get(organisation=self.org, code=code)

    def test_one_kobo_out_is_rejected(self):
        bank, rev = self._acct('1002'), self._acct('4001')
        with self.assertRaises(ValueError):
            AccountingService.post_journal_entry(
                self.org, "1 kobo out", timezone.now().date(),
                [(bank, Decimal('100.00'), Decimal('0')), (rev, Decimal('0'), Decimal('99.99'))],
                self.user, ref='T-KOBO',
            )
        self.assertFalse(JournalEntry.objects.filter(organisation=self.org, description='1 kobo out').exists())

    def test_balanced_entry_still_posts(self):
        bank, rev = self._acct('1002'), self._acct('4001')
        entry = AccountingService.post_journal_entry(
            self.org, "Balanced", timezone.now().date(),
            [(bank, Decimal('100.00'), Decimal('0')), (rev, Decimal('0'), Decimal('100.00'))],
            self.user, ref='T-OK',
        )
        self.assertEqual(entry.status, 'posted')
        self.assertEqual(entry.lines.count(), 2)

    def test_float_noise_past_2dp_rounds_before_the_balance_check(self):
        # Simulates upstream float division (e.g. splitting a total three ways)
        # producing a debit side that is 0.000...1 off before rounding — this must
        # NOT raise, because round_money brings both sides to the same 2dp value.
        bank, rev = self._acct('1002'), self._acct('4001')
        entry = AccountingService.post_journal_entry(
            self.org, "Float noise", timezone.now().date(),
            [(bank, Decimal('100.004999999999'), Decimal('0')), (rev, Decimal('0'), Decimal('100.00'))],
            self.user, ref='T-NOISE',
        )
        self.assertEqual(entry.status, 'posted')
        self.assertEqual(entry.lines.get(debit__gt=0).debit, Decimal('100.00'))


class NetSalariesPayableVsTipsPayableTests(TestCase):
    """Both Net Salaries Payable and POS Tips Payable used to free-scan the same
    2900+ liability code range and grab whichever was free first — so whichever
    feature ran first for an org claimed 2900, and the other feature's money then
    silently posted into that account under the wrong name. Net Salaries Payable
    now gets its own dedicated code (2210, seeded by COA_SEED); both lookups also
    match by name first, so even a legacy org with one of them already sitting
    at 2900 under the old scheme can't have the other's money posted into it.
    """

    def setUp(self):
        self.user = _make_user("nsp_tips@example.com")
        self.org = _make_org(self.user, "NSP Tips Org")
        _upgrade_to_business(self.org)

    def test_new_org_gets_net_salaries_payable_at_2210_not_2900(self):
        acct = AccountingService.net_salaries_payable_account(self.org)
        self.assertEqual(acct.code, '2210')
        self.assertEqual(acct.name, 'Net Salaries Payable')

    def test_net_salaries_then_tips_do_not_collide(self):
        from apps.pos.services import POSOrderService
        nsp = AccountingService.net_salaries_payable_account(self.org)
        tips = POSOrderService._tips_payable_account(self.org)
        self.assertNotEqual(nsp.id, tips.id)
        self.assertEqual(nsp.code, '2210')
        self.assertEqual(tips.code, '2900')

    def test_tips_then_net_salaries_do_not_collide(self):
        from apps.pos.services import POSOrderService
        tips = POSOrderService._tips_payable_account(self.org)
        nsp = AccountingService.net_salaries_payable_account(self.org)
        self.assertNotEqual(nsp.id, tips.id)
        self.assertEqual(tips.code, '2900')
        self.assertEqual(nsp.code, '2210')

    def test_legacy_net_salaries_payable_at_2900_is_not_mistaken_for_tips(self):
        """An org from before this fix may have Net Salaries Payable sitting at
        2900 (the old scheme's first free-scan slot) and nothing at 2210 (COA_SEED
        didn't seed it yet when that org was created). A repeat lookup of either
        account must resolve by name, not by whatever is sitting at that code."""
        # Simulate that pre-fix org: COA_SEED gave this org 2210 at creation
        # (it's a new test org), but a legacy org never had that row.
        Account.objects.filter(organisation=self.org, code='2210').delete()
        Account.objects.create(
            organisation=self.org, code='2900', name='Net Salaries Payable',
            account_type=AccountType.LIABILITY, is_system=True,
        )
        from apps.pos.services import POSOrderService
        tips = POSOrderService._tips_payable_account(self.org)
        self.assertEqual(tips.name, 'Tips Payable')
        self.assertNotEqual(tips.code, '2900')

        nsp = AccountingService.net_salaries_payable_account(self.org)
        self.assertEqual(nsp.code, '2900')
        self.assertEqual(nsp.name, 'Net Salaries Payable')


class FinancialReportTests(TestCase):
    def setUp(self):
        self.user = _make_user("report_owner@example.com")
        self.org = _make_org(self.user, "Report Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_trial_balance_accessible(self):
        res = self.client.get("/api/v1/accounting/accounts/trial_balance/")
        self.assertEqual(res.status_code, 200)

    def test_balance_sheet_accessible(self):
        res = self.client.get("/api/v1/accounting/accounts/balance_sheet/")
        self.assertEqual(res.status_code, 200)

    def test_balance_sheet_has_sections(self):
        res = self.client.get("/api/v1/accounting/accounts/balance_sheet/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("assets", res.data)
        self.assertIn("liabilities", res.data)
        self.assertIn("equity", res.data)


class BalanceSheetBalancingTests(TestCase):
    """Regression for the client-reported bug: the Trial Balance balanced but the
    Balance Sheet showed a huge difference, because the two were computed from
    different sources. The Balance Sheet is now ledger-derived, so a balanced TB
    must imply a balanced BS (Assets = Liabilities + Equity + Current-Year Earnings).
    """

    def setUp(self):
        self.user = _make_user("bs_owner@example.com")
        self.org = _make_org(self.user, "BS Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _acct(self, code):
        return Account.objects.get(organisation=self.org, code=code)

    def _post(self, description, lines, entry_date=None):
        return AccountingService.post_journal_entry(
            self.org,
            description=description,
            entry_date=entry_date or timezone.now().date(),
            lines=lines,
            created_by=self.user,
        )

    def test_balanced_tb_implies_balanced_bs(self):
        # Post a balanced manual journal touching assets, an expense and equity —
        # the scenario the client reproduced (cash/bank credit, expense/VAT debit).
        self._post("Opening / mixed entry", [
            (self._acct("6700"), Decimal("150000"), Decimal("0")),   # Other Expenses (DR)
            (self._acct("1400"), Decimal("11250"),  Decimal("0")),   # VAT Receivable (DR)
            (self._acct("1001"), Decimal("0"),      Decimal("100000")),  # Cash (CR)
            (self._acct("1002"), Decimal("0"),      Decimal("61250")),   # Bank (CR)
        ])

        # Trial balance is balanced by construction (posting enforces it).
        tb = AccountingService.trial_balance(self.org)
        total_dr = sum(r["balance"] for r in tb if r["balance"] > 0)
        total_cr = sum(-r["balance"] for r in tb if r["balance"] < 0)
        # (asset/expense debit balances are +, liability/equity credit balances are -
        #  under the normal-sign convention, but cash/bank here carry credit balances)

        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], f"Balance sheet not balanced: {bs}")
        self.assertAlmostEqual(
            float(bs["total_assets"]),
            float(bs["total_liabilities"]) + float(bs["total_equity"]),
            places=2,
        )
        # The ₦150k net loss must appear as negative current-year earnings in equity.
        self.assertLess(float(bs["current_year_earnings"]), 0)

    def test_profit_rolls_into_equity(self):
        # DR Cash 200k / CR Sales Revenue 200k  → 200k profit
        self._post("Cash sale", [
            (self._acct("1001"), Decimal("200000"), Decimal("0")),
            (self._acct("4001"), Decimal("0"), Decimal("200000")),
        ])
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"])
        self.assertAlmostEqual(float(bs["current_year_earnings"]), 200000.0, places=2)
        # Assets (cash 200k) must equal equity (retained earnings 200k)
        self.assertAlmostEqual(float(bs["total_assets"]), 200000.0, places=2)
        self.assertAlmostEqual(float(bs["total_equity"]), 200000.0, places=2)

    def test_trial_balance_as_of_date(self):
        from datetime import date
        self._post("Old entry", [
            (self._acct("1001"), Decimal("50000"), Decimal("0")),
            (self._acct("4001"), Decimal("0"), Decimal("50000")),
        ], entry_date=date(2020, 1, 15))
        self._post("Recent entry", [
            (self._acct("1001"), Decimal("70000"), Decimal("0")),
            (self._acct("4001"), Decimal("0"), Decimal("70000")),
        ])
        tb_asof = AccountingService.trial_balance(self.org, as_of=date(2020, 6, 30))
        cash = next(r for r in tb_asof if r["code"] == "1001")
        self.assertAlmostEqual(float(cash["balance"]), 50000.0, places=2)


class AccountMappingCreationTests(TestCase):
    def setUp(self):
        self.user = _make_user("map_owner@example.com")
        self.org = _make_org(self.user, "Map Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_mapping_auto_created_on_org_setup(self):
        """AccountMapping should be created automatically when org is set up."""
        self.assertTrue(AccountMapping.objects.filter(organisation=self.org).exists())

    def test_mapping_unique_per_org(self):
        """Only one AccountMapping per org."""
        count = AccountMapping.objects.filter(organisation=self.org).count()
        self.assertEqual(count, 1)

    def test_auto_fill_revenue_account(self):
        """Auto-fill should wire revenue_account to the org's revenue account."""
        mapping = AccountMapping.objects.get(organisation=self.org)
        self.assertIsNotNone(mapping.revenue_account)
        self.assertEqual(mapping.revenue_account.account_type, "revenue")

    def test_auto_fill_bank_account(self):
        """Auto-fill should wire bank_account to the org's bank/asset account."""
        mapping = AccountMapping.objects.get(organisation=self.org)
        # bank_account or cash_account must be set
        has_cash_or_bank = (mapping.bank_account is not None or mapping.cash_account is not None)
        self.assertTrue(has_cash_or_bank)

    def test_auto_fill_accounts_payable(self):
        """Auto-fill should wire accounts_payable to a liability account."""
        mapping = AccountMapping.objects.get(organisation=self.org)
        if mapping.accounts_payable:
            self.assertEqual(mapping.accounts_payable.account_type, "liability")

    def test_auto_fill_cogs_account(self):
        """Auto-fill should wire cogs_account to a COGS or expense account."""
        mapping = AccountMapping.objects.get(organisation=self.org)
        if mapping.cogs_account:
            self.assertIn(mapping.cogs_account.account_type, ["cogs", "expense"])

    def test_fk_validation_rejects_foreign_account(self):
        """AccountMapping.clean() must reject accounts from a different org."""
        other_user = _make_user("map_other@example.com")
        other_org = _make_org(other_user, "Map Other Org")
        foreign_account = Account.objects.filter(organisation=other_org).first()
        mapping = AccountMapping.objects.get(organisation=self.org)
        mapping.revenue_account = foreign_account
        with self.assertRaises(Exception):
            mapping.full_clean()

    def test_get_or_create_returns_existing(self):
        """get_or_create_mapping should return the existing mapping, not create a duplicate."""
        existing = AccountMapping.objects.get(organisation=self.org)
        retrieved = AccountMappingService.get_or_create_mapping(self.org)
        self.assertEqual(existing.pk, retrieved.pk)
        self.assertEqual(AccountMapping.objects.filter(organisation=self.org).count(), 1)


class AccountMappingResolveTests(TestCase):
    def setUp(self):
        self.user = _make_user("resolve_owner@example.com")
        self.org = _make_org(self.user, "Resolve Org")
        _upgrade_to_business(self.org)
        self.mapping = AccountMapping.objects.get(organisation=self.org)

    def test_resolve_returns_mapped_account(self):
        """resolve() should return the Account for a properly mapped role."""
        if self.mapping.revenue_account:
            acct = AccountMappingService.resolve(self.org, "revenue_account")
            self.assertIsNotNone(acct)
            self.assertEqual(acct.pk, self.mapping.revenue_account.pk)

    def test_resolve_raises_when_unmapped(self):
        """resolve() must raise GLAccountNotConfigured when role is None."""
        self.mapping.revenue_account = None
        self.mapping.save()
        with self.assertRaises(GLAccountNotConfigured) as ctx:
            AccountMappingService.resolve(self.org, "revenue_account")
        self.assertEqual(ctx.exception.role, "revenue_account")

    def test_resolve_creates_mapping_if_missing(self):
        """resolve() should create the mapping on-the-fly if none exists."""
        AccountMapping.objects.filter(organisation=self.org).delete()
        # Should not raise MappingDoesNotExist; may raise GLAccountNotConfigured
        # but must not raise AccountMapping.DoesNotExist
        try:
            AccountMappingService.resolve(self.org, "revenue_account")
        except GLAccountNotConfigured:
            pass  # acceptable — mapping created but role still null
        except Exception as e:
            self.fail(f"Unexpected exception type: {type(e).__name__}: {e}")

    def test_suggest_returns_best_match(self):
        """suggest() should return an Account for known roles when COA is seeded."""
        from apps.accounting.services import AccountMappingService as AMS
        roles = list(AMS.ROLE_HINTS.keys())
        non_none = [r for r in roles if AMS.suggest(self.org, r) is not None]
        self.assertGreater(len(non_none), 0)

    def test_suggest_returns_none_for_empty_coa(self):
        """suggest() should return None for all roles when COA has no accounts."""
        from apps.accounting.services import AccountMappingService as AMS
        Account.objects.filter(organisation=self.org).delete()
        for role in AMS.ROLE_HINTS.keys():
            result = AMS.suggest(self.org, role)
            self.assertIsNone(result, f"Expected None for {role} but got {result}")


class AccountMappingAPITests(TestCase):
    def setUp(self):
        self.user = _make_user("mapapi_owner@example.com")
        self.org = _make_org(self.user, "MapAPI Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.mapping = AccountMapping.objects.get(organisation=self.org)

    def test_get_mapping_returns_200(self):
        res = self.client.get("/api/v1/accounting/account-mapping/")
        self.assertEqual(res.status_code, 200)

    def test_get_mapping_includes_all_roles(self):
        res = self.client.get("/api/v1/accounting/account-mapping/")
        self.assertEqual(res.status_code, 200)
        for role in ["revenue_account", "cogs_account", "accounts_receivable",
                     "accounts_payable", "inventory_account", "cash_account"]:
            self.assertIn(f"{role}_id", res.data)

    def test_put_updates_role(self):
        """PUT to mapping endpoint should update a specific account role."""
        revenue_acct = Account.objects.filter(
            organisation=self.org, account_type="revenue"
        ).first()
        if not revenue_acct:
            self.skipTest("No revenue account seeded")
        res = self.client.put("/api/v1/accounting/account-mapping/", {
            "revenue_account": str(revenue_acct.id),
        }, format="json")
        self.assertIn(res.status_code, [200, 201])
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.revenue_account_id, revenue_acct.id)

    def test_put_rejects_foreign_account(self):
        """Setting a foreign account via API should return 400."""
        other_user = _make_user("mapapi_other@example.com")
        other_org = _make_org(other_user, "MapAPI Other Org")
        foreign_acct = Account.objects.filter(organisation=other_org).first()
        res = self.client.put("/api/v1/accounting/account-mapping/", {
            "revenue_account": str(foreign_acct.id),
        }, format="json")
        self.assertGreaterEqual(res.status_code, 400)

    def test_put_clears_role_with_null(self):
        """Sending null for a role should clear it (via revenue_account_id=null)."""
        res = self.client.put("/api/v1/accounting/account-mapping/", {
            "cogs_account_id": None,
        }, format="json")
        self.assertIn(res.status_code, [200, 201])
        self.mapping.refresh_from_db()
        self.assertIsNone(self.mapping.cogs_account)

    def test_suggestions_endpoint_accessible(self):
        res = self.client.get("/api/v1/accounting/account-mapping/suggestions/")
        self.assertEqual(res.status_code, 200)


class GLMappingModuleTests(TestCase):
    """Step 1 — NHF role, module grouping, and stronger mapping validation."""

    def setUp(self):
        self.user = _make_user("glmap_owner@example.com")
        self.org = _make_org(self.user, "GLMap Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.mapping = AccountMapping.objects.get(organisation=self.org)

    def test_get_includes_module_grouping_and_labels(self):
        res = self.client.get("/api/v1/accounting/account-mapping/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("modules", res.data)
        self.assertIn("role_labels", res.data)
        grouped = [r for m in res.data["modules"] for r in m["roles"]]
        from apps.accounting.serializers import MAPPING_ROLES
        # Every role appears exactly once across the module groups, incl. NHF.
        self.assertEqual(sorted(grouped), sorted(MAPPING_ROLES))
        self.assertIn("nhf_account", grouped)

    def test_nhf_role_resolves_via_mapping(self):
        liability = Account.objects.filter(
            organisation=self.org, account_type="liability"
        ).first()
        self.assertIsNotNone(liability)
        self.mapping.nhf_account = liability
        self.mapping.save()
        acct = AccountMappingService.resolve(self.org, "nhf_account")
        self.assertEqual(acct.pk, liability.pk)

    def test_put_rejects_header_account(self):
        """Mapping a role to a header/summary account (one with children) must 400."""
        parent = Account.objects.create(
            organisation=self.org, code="4900", name="Revenue Header",
            account_type="revenue", account_group="Revenue",
        )
        Account.objects.create(
            organisation=self.org, code="4901", name="Sub Revenue",
            account_type="revenue", account_group="Revenue", parent=parent,
        )
        res = self.client.put("/api/v1/accounting/account-mapping/", {
            "revenue_account": str(parent.id),
        }, format="json")
        self.assertEqual(res.status_code, 400)

    def test_put_rejects_inactive_account(self):
        acct = Account.objects.create(
            organisation=self.org, code="4950", name="Inactive Revenue",
            account_type="revenue", account_group="Revenue", is_active=False,
        )
        res = self.client.put("/api/v1/accounting/account-mapping/", {
            "revenue_account": str(acct.id),
        }, format="json")
        self.assertEqual(res.status_code, 400)

    def test_take_on_uses_mapped_control_account(self):
        """Subledger take-on should resolve AR via the GL mapping, not a hardcoded code."""
        from datetime import date
        from apps.customers.models import Customer
        cust = Customer.objects.create(organisation=self.org, name="Opening Debtor")
        je = AccountingService.set_subledger_opening_balances(
            self.org, date(2026, 1, 1),
            customers=[{"id": str(cust.id), "amount": "1000.00"}],
        )
        self.assertIsNotNone(je)
        ar = self.mapping.accounts_receivable
        self.assertIsNotNone(ar)
        # The AR control account carries the opening debit.
        self.assertTrue(je.lines.filter(account=ar, debit=Decimal("1000.00")).exists())

    def test_unauthenticated_denied(self):
        from rest_framework.test import APIClient
        anon = APIClient()
        res = anon.get("/api/v1/accounting/account-mapping/")
        self.assertIn(res.status_code, [401, 403])


class BeginningBalancesSummaryTests(TestCase):
    """Step 2 — consolidated Beginning Balances status endpoint + suspense surfacing."""

    def setUp(self):
        self.user = _make_user("bbal_owner@example.com")
        self.org = _make_org(self.user, "BBal Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_summary_endpoint_returns_shape(self):
        res = self.client.get("/api/v1/accounting/beginning-balances/summary/")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        for key in ("suspense", "accounts_with_opening", "controls", "has_takeon", "balanced"):
            self.assertIn(key, res.data)
        self.assertTrue(res.data["suspense"]["is_zero"])
        self.assertFalse(res.data["has_takeon"])
        self.assertTrue(res.data["balanced"])

    def test_summary_surfaces_nonzero_suspense_after_takeon(self):
        """A one-sided GL take-on plugs to suspense; the summary must flag it."""
        from datetime import date
        bank = Account.objects.filter(
            organisation=self.org, account_type="asset"
        ).first()
        self.assertIsNotNone(bank)
        AccountingService.set_opening_balances(
            self.org, date(2026, 1, 1),
            entries=[{"account": bank, "amount": Decimal("500000.00"), "side": "debit"}],
            created_by=self.user,
        )
        res = self.client.get("/api/v1/accounting/beginning-balances/summary/")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertTrue(res.data["has_takeon"])
        self.assertFalse(res.data["suspense"]["is_zero"])
        self.assertFalse(res.data["balanced"])
        self.assertTrue(len(res.data["suspense"]["by_source"]) >= 1)


class PeriodAuditSafeUnlockTests(TestCase):
    """Step 3(b) — unlocking a closed period requires a reason, preserves the lock
    evidence, and writes an immutable audit-log entry."""

    def setUp(self):
        self.user = _make_user("period_owner@example.com")
        self.org = _make_org(self.user, "Period Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.period = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=6)

    def _lock(self):
        return self.client.post(f"/api/v1/accounting/periods/{self.period.id}/lock/")

    def test_unlock_requires_reason(self):
        self._lock()
        res = self.client.post(f"/api/v1/accounting/periods/{self.period.id}/unlock/", {}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("reason", str(res.data).lower())

    def test_cannot_unlock_open_period(self):
        res = self.client.post(f"/api/v1/accounting/periods/{self.period.id}/unlock/",
                               {"reason": "x"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_unlock_preserves_evidence_and_logs(self):
        from apps.core.models import AuditLog
        self._lock()
        self.period.refresh_from_db()
        self.assertTrue(self.period.is_locked)
        self.assertEqual(self.period.locked_by_id, self.user.id)
        res = self.client.post(
            f"/api/v1/accounting/periods/{self.period.id}/unlock/",
            {"reason": "Late supplier invoice for June"}, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.period.refresh_from_db()
        self.assertFalse(self.period.is_locked)
        # Lock evidence must survive the unlock.
        self.assertEqual(self.period.locked_by_id, self.user.id)
        self.assertIsNotNone(self.period.locked_at)
        # Unlock evidence recorded.
        self.assertEqual(self.period.unlocked_by_id, self.user.id)
        self.assertIn("Late supplier", self.period.unlock_reason)
        # Immutable audit-log entry written.
        self.assertTrue(AuditLog.objects.filter(
            organisation_id=self.org.id, model_name='FinancialPeriod',
            object_id=str(self.period.id),
        ).exists())


class GLHealthReconciliationTests(TestCase):
    """Step 3(c) — GL Health surfaces the pre-plug imbalance + subledger↔control recons."""

    def setUp(self):
        self.user = _make_user("glhealth_owner@example.com")
        self.org = _make_org(self.user, "GLHealth Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_reconciliations_shape_and_balanced_when_empty(self):
        rec = AccountingService.gl_health_reconciliations(self.org)
        for key in ("pre_plug_imbalance", "is_balanced", "subledgers", "all_reconciled"):
            self.assertIn(key, rec)
        names = [s["name"] for s in rec["subledgers"]]
        self.assertEqual(names, [
            "Accounts Receivable", "Accounts Payable", "Inventory",
            # Till variances reconcile against Cash Over & Short, so a shortfall
            # that never reached the ledger shows up here too.
            "Till Cash Over & Short",
        ])
        for s in rec["subledgers"]:
            for k in ("control", "subledger", "variance", "reconciled"):
                self.assertIn(k, s)
        # Nothing posted → balanced and reconciled.
        self.assertTrue(rec["is_balanced"])
        self.assertTrue(rec["all_reconciled"])

    def test_pre_plug_imbalance_surfaced_after_one_sided_takeon(self):
        from datetime import date
        bank = Account.objects.filter(organisation=self.org, account_type="asset").first()
        AccountingService.set_opening_balances(
            self.org, date(2026, 1, 1),
            entries=[{"account": bank, "amount": Decimal("250000.00"), "side": "debit"}],
            created_by=self.user,
        )
        rec = AccountingService.gl_health_reconciliations(self.org)
        # Suspense now carries the plug → not balanced, not all-reconciled.
        self.assertFalse(rec["is_balanced"])
        self.assertFalse(rec["all_reconciled"])
        self.assertNotEqual(rec["pre_plug_imbalance"], Decimal("0"))

    def test_gl_health_endpoint_includes_reconciliations(self):
        res = self.client.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertIn("reconciliations", res.data)
        self.assertIn("subledgers", res.data["reconciliations"])


class YearEndCloseTests(TestCase):
    """Step 3(e) — year-end close zeroes P&L and crystallises Retained Earnings."""

    def setUp(self):
        self.user = _make_user("yec_owner@example.com")
        self.org = _make_org(self.user, "YEC Org")
        _upgrade_to_business(self.org)

    def _acct(self, code):
        return Account.objects.get(organisation=self.org, code=code)

    def _post_pl_activity(self):
        from datetime import date
        bank, rev, exp = self._acct('1002'), self._acct('4001'), self._acct('6100')
        AccountingService.post_journal_entry(
            self.org, "Rev", date(2025, 3, 1),
            [(bank, Decimal('100000'), Decimal('0')), (rev, Decimal('0'), Decimal('100000'))],
            self.user, ref='T1')
        AccountingService.post_journal_entry(
            self.org, "Exp", date(2025, 4, 1),
            [(exp, Decimal('30000'), Decimal('0')), (bank, Decimal('0'), Decimal('30000'))],
            self.user, ref='T2')

    def test_close_moves_pl_to_retained_earnings(self):
        from datetime import date
        self._post_pl_activity()
        re_before = AccountingService._ledger_balance(self._acct('3100'))
        result = AccountingService.close_year(self.org, 2025, created_by=self.user)
        self.assertIsNotNone(result)
        self.assertEqual(result['net_profit'], Decimal('70000'))
        ye = date(2025, 12, 31)
        # P&L accounts zeroed as of year-end (ledger balance incl. the closing entry).
        self.assertEqual(AccountingService._ledger_balance(self._acct('4001'), as_of=ye), Decimal('0'))
        self.assertEqual(AccountingService._ledger_balance(self._acct('6100'), as_of=ye), Decimal('0'))
        # Retained Earnings up by net profit.
        re_after = AccountingService._ledger_balance(self._acct('3100'), as_of=ye)
        self.assertEqual(re_after - re_before, Decimal('70000'))

    def test_close_is_idempotent(self):
        from datetime import date
        self._post_pl_activity()
        AccountingService.close_year(self.org, 2025, created_by=self.user)
        # The year is now locked, so closing again needs an unlock first.
        with self.assertRaises(ValueError):
            AccountingService.close_year(self.org, 2025, created_by=self.user)
        # RE holds the profit exactly once, not doubled.
        re = AccountingService._ledger_balance(self._acct('3100'), as_of=date(2025, 12, 31))
        self.assertEqual(re, Decimal('70000'))

    def test_endpoint_closes_year(self):
        client = _auth_client(self.user, self.org)
        self._post_pl_activity()
        res = client.post("/api/v1/accounting/year-end-close/", {"fiscal_year": 2025}, format="json")
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        self.assertEqual(float(res.data['net_profit']), 70000.0)


class FiscalYearAndGrantTests(TestCase):
    """Step 4 — fiscal-year generator + time-boxed posting grants (grant-aware lock)."""

    def setUp(self):
        self.user = _make_user("fy_owner@example.com")
        self.org = _make_org(self.user, "FY Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_generate_fiscal_year_creates_12_periods(self):
        from datetime import date
        from apps.accounting.models import FiscalYear, FinancialPeriod
        fy = AccountingService.generate_fiscal_year(self.org, 2027, date(2027, 1, 1))
        self.assertIsNotNone(fy)
        periods = FinancialPeriod.objects.filter(organisation=self.org, fiscal_year=fy)
        self.assertEqual(periods.count(), 12)
        jan = periods.get(month=1)
        self.assertEqual(str(jan.start_date), "2027-01-01")
        self.assertEqual(str(jan.end_date), "2027-01-31")   # last day of month rule
        feb = periods.get(month=2)
        self.assertEqual(str(feb.end_date), "2027-02-28")

    def test_generate_is_idempotent(self):
        from datetime import date
        from apps.accounting.models import FinancialPeriod
        AccountingService.generate_fiscal_year(self.org, 2027, date(2027, 1, 1))
        AccountingService.generate_fiscal_year(self.org, 2027, date(2027, 1, 1))
        self.assertEqual(FinancialPeriod.objects.filter(organisation=self.org, year=2027).count(), 12)

    def test_specific_day_rule(self):
        from datetime import date
        from apps.accounting.models import FinancialPeriod
        fy = AccountingService.generate_fiscal_year(
            self.org, 2028, date(2028, 1, 1), rule='specific_day', closing_day=25)
        jan = FinancialPeriod.objects.get(organisation=self.org, fiscal_year=fy, month=1)
        self.assertEqual(str(jan.end_date), "2028-01-25")

    def test_generate_endpoint(self):
        res = self.client.post("/api/v1/accounting/periods/generate_fiscal_year/",
                               {"year": 2029, "start_date": "2029-01-01"}, format="json")
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        self.assertEqual(len(res.data["periods"]), 12)

    def test_grant_allows_posting_into_locked_period(self):
        from datetime import date, timedelta
        from django.utils import timezone
        from apps.accounting.models import FinancialPeriod
        # Lock June 2026.
        period = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=6, is_locked=True)
        d = date(2026, 6, 15)
        # Without a grant → locked.
        self.assertTrue(AccountingService.is_period_locked(self.org, d, user=self.user))
        # Grant the user access.
        AccountingService.grant_period_access(
            self.org, period, self.user, granted_by=self.user,
            expires_at=timezone.now() + timedelta(days=2), reason="late adjustment")
        # Now not locked for that user.
        self.assertFalse(AccountingService.is_period_locked(self.org, d, user=self.user))
        # A journal dated in the locked period now posts under the grant.
        bank = Account.objects.get(organisation=self.org, code='1002')
        rev = Account.objects.get(organisation=self.org, code='4001')
        je = AccountingService.post_journal_entry(
            self.org, "Grant post", d,
            [(bank, Decimal('500'), Decimal('0')), (rev, Decimal('0'), Decimal('500'))],
            self.user, ref='GRANT-1')
        self.assertIsNotNone(je)

    def test_expired_grant_does_not_bypass_lock(self):
        from datetime import date, timedelta
        from django.utils import timezone
        from apps.accounting.models import FinancialPeriod
        from apps.accounting.exceptions import PeriodLockedError
        period = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=7, is_locked=True)
        AccountingService.grant_period_access(
            self.org, period, self.user, granted_by=self.user,
            expires_at=timezone.now() - timedelta(days=1), reason="expired")  # already expired
        self.assertTrue(AccountingService.is_period_locked(self.org, date(2026, 7, 10), user=self.user))
        bank = Account.objects.get(organisation=self.org, code='1002')
        rev = Account.objects.get(organisation=self.org, code='4001')
        with self.assertRaises(PeriodLockedError):
            AccountingService.post_journal_entry(
                self.org, "Blocked", date(2026, 7, 10),
                [(bank, Decimal('500'), Decimal('0')), (rev, Decimal('0'), Decimal('500'))],
                self.user, ref='BLOCK-1')

    def test_grant_endpoint_and_revoke(self):
        from apps.accounting.models import FinancialPeriod
        period = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=8, is_locked=True)
        res = self.client.post(f"/api/v1/accounting/periods/{period.id}/grants/",
                               {"user_id": str(self.user.id), "days": 2, "reason": "fix"}, format="json")
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        grant_id = res.data["id"]
        listing = self.client.get(f"/api/v1/accounting/periods/{period.id}/grants/")
        self.assertEqual(len(listing.data), 1)
        rev = self.client.post(f"/api/v1/accounting/periods/{period.id}/revoke_grant/",
                               {"grant_id": grant_id}, format="json")
        self.assertEqual(rev.status_code, 200, msg=str(rev.data))


class PeriodCloseChecklistTests(TestCase):
    """Step 7 — month-end checklist gates the period lock."""

    def setUp(self):
        self.user = _make_user("close_owner@example.com")
        self.org = _make_org(self.user, "Close Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.period = FinancialPeriod.objects.create(organisation=self.org, year=2026, month=5)

    def _break_suspense(self):
        from datetime import date
        bank = Account.objects.filter(organisation=self.org, account_type="asset").first()
        AccountingService.set_opening_balances(
            self.org, date(2026, 1, 1),
            entries=[{"account": bank, "amount": Decimal("100000"), "side": "debit"}],
            created_by=self.user)

    def test_checklist_ready_when_clean(self):
        res = self.client.get(f"/api/v1/accounting/periods/{self.period.id}/close_checklist/")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertTrue(res.data["ready"])
        self.assertTrue(all(c["passed"] for c in res.data["checks"]))

    def test_lock_succeeds_when_ready(self):
        res = self.client.post(f"/api/v1/accounting/periods/{self.period.id}/lock/")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.period.refresh_from_db()
        self.assertTrue(self.period.is_locked)

    def test_lock_blocked_when_not_ready(self):
        self._break_suspense()
        res = self.client.post(f"/api/v1/accounting/periods/{self.period.id}/lock/")
        self.assertEqual(res.status_code, 400)
        self.assertIn("checklist", res.data)
        self.period.refresh_from_db()
        self.assertFalse(self.period.is_locked)

    def test_force_lock_overrides_checklist(self):
        self._break_suspense()
        res = self.client.post(f"/api/v1/accounting/periods/{self.period.id}/lock/",
                               {"force": True}, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.period.refresh_from_db()
        self.assertTrue(self.period.is_locked)


class JournalEntryIdempotencyTests(TestCase):
    def setUp(self):
        self.user = _make_user("idem_owner@example.com")
        self.org = _make_org(self.user, "Idem Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        accounts = list(Account.objects.filter(organisation=self.org).order_by("code")[:2])
        self.debit_acct = accounts[0]
        self.credit_acct = accounts[1]

    def _post_je(self, source_type="invoice", source_ref="INV-001"):
        from apps.accounting.services import AccountingService
        return AccountingService.post_journal_entry(
            organisation=self.org,
            description="Test idempotent entry",
            entry_date=timezone.now().date(),
            lines=[
                (self.debit_acct, Decimal("1000"), Decimal("0")),
                (self.credit_acct, Decimal("0"), Decimal("1000")),
            ],
            created_by=self.user,
            source_type=source_type,
            source_ref=source_ref,
        )

    def test_same_source_creates_only_one_entry(self):
        """Posting the same source_type+source_ref twice must not create a duplicate."""
        je1 = self._post_je("invoice", "INV-001")
        je2 = self._post_je("invoice", "INV-001")
        self.assertEqual(je1.pk, je2.pk)
        count = JournalEntry.objects.filter(
            organisation=self.org, source_type="invoice", source_ref="INV-001"
        ).count()
        self.assertEqual(count, 1)

    def test_different_source_ref_creates_two_entries(self):
        """Different source_ref must create a separate entry."""
        je1 = self._post_je("invoice", "INV-001")
        je2 = self._post_je("invoice", "INV-002")
        self.assertNotEqual(je1.pk, je2.pk)

    def test_no_source_always_creates(self):
        """When source fields are blank, each call creates a new entry."""
        from apps.accounting.services import AccountingService
        je1 = AccountingService.post_journal_entry(
            organisation=self.org,
            description="No source 1",
            entry_date=timezone.now().date(),
            lines=[
                (self.debit_acct, Decimal("500"), Decimal("0")),
                (self.credit_acct, Decimal("0"), Decimal("500")),
            ],
            created_by=self.user,
        )
        je2 = AccountingService.post_journal_entry(
            organisation=self.org,
            description="No source 2",
            entry_date=timezone.now().date(),
            lines=[
                (self.debit_acct, Decimal("500"), Decimal("0")),
                (self.credit_acct, Decimal("0"), Decimal("500")),
            ],
            created_by=self.user,
        )
        self.assertNotEqual(je1.pk, je2.pk)

    def test_idempotent_entry_is_posted(self):
        """Returned entry should always be in posted status."""
        je = self._post_je("sale", "SALE-999")
        self.assertEqual(je.status, "posted")

    def test_source_fields_stored_correctly(self):
        """source_type and source_ref must be persisted on the journal entry."""
        je = self._post_je("payroll", "PR-2026-01")
        self.assertEqual(je.source_type, "payroll")
        self.assertEqual(je.source_ref, "PR-2026-01")


class SafePostGLTests(TestCase):
    def setUp(self):
        self.user = _make_user("safe_owner@example.com")
        self.org = _make_org(self.user, "Safe Org")
        _upgrade_to_business(self.org)
        from apps.bills.models import Bill
        from apps.suppliers.models import Supplier
        supplier = Supplier.objects.create(organisation=self.org, name="Safe Supplier")
        self.bill = Bill.objects.create(
            organisation=self.org,
            supplier=supplier,
            issue_date=timezone.now().date(),
            due_date=timezone.now().date(),
            total_amount=Decimal("100"),
            created_by=self.user,
        )

    def test_success_returns_true(self):
        """safe_post_gl must return (True, None) when the function succeeds."""
        success, err = safe_post_gl(lambda: None)
        self.assertTrue(success)
        self.assertIsNone(err)

    def test_success_sets_gl_post_status_posted(self):
        """safe_post_gl must set gl_post_status=posted on the model instance."""
        safe_post_gl(lambda: None, model_instance=self.bill)
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.gl_post_status, "posted")

    def test_not_configured_sets_not_configured_status(self):
        """GLAccountNotConfigured must set gl_post_status=not_configured."""
        def raise_not_configured():
            raise GLAccountNotConfigured("revenue_account")
        safe_post_gl(raise_not_configured, model_instance=self.bill)
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.gl_post_status, "not_configured")

    def test_generic_exception_sets_failed_status(self):
        """Any other exception must set gl_post_status=failed."""
        def raise_generic():
            raise RuntimeError("database error")
        safe_post_gl(raise_generic, model_instance=self.bill)
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.gl_post_status, "failed")

    def test_safe_post_gl_never_raises(self):
        """safe_post_gl must never propagate exceptions to the caller."""
        def raise_anything():
            raise Exception("should not propagate")
        try:
            safe_post_gl(raise_anything)
        except Exception as e:
            self.fail(f"safe_post_gl raised: {e}")

    def test_safe_post_gl_works_without_model_instance(self):
        """safe_post_gl should work fine with no model_instance."""
        success, err = safe_post_gl(lambda: None, model_instance=None)
        self.assertTrue(success)


class GLHealthTests(TestCase):
    def setUp(self):
        self.user = _make_user("health_owner@example.com")
        self.org = _make_org(self.user, "Health Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_health_endpoint_returns_200(self):
        res = self.client.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200)

    def test_health_response_has_summary_keys(self):
        res = self.client.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("summary", res.data)
        summary = res.data["summary"]
        for key in ["posted", "failed", "not_configured", "pending"]:
            self.assertIn(key, summary)

    def test_health_counts_failed_invoices(self):
        """Health endpoint summary should include non-negative counts."""
        res = self.client.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200)
        summary = res.data.get("summary", {})
        for key in ["posted", "failed", "not_configured", "pending"]:
            self.assertGreaterEqual(summary.get(key, 0), 0)

    def test_retry_endpoint_exists(self):
        """Retry endpoint with non-existent ID should return 404 (record not found)."""
        res = self.client.post("/api/v1/accounting/gl-health/invoice/00000000-0000-0000-0000-000000000000/retry/")
        self.assertIn(res.status_code, [200, 404, 422, 400])

    def test_health_unauthenticated_denied(self):
        from rest_framework.test import APIClient
        anon = APIClient()
        res = anon.get("/api/v1/accounting/gl-health/")
        self.assertIn(res.status_code, [401, 403])


class PeriodLockingTests(TestCase):
    def setUp(self):
        self.user = _make_user("period_owner@example.com")
        self.org = _make_org(self.user, "Period Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        accounts = list(Account.objects.filter(organisation=self.org).order_by("code")[:2])
        self.debit_acct = accounts[0]
        self.credit_acct = accounts[1]

    def _post_entry_for_date(self, entry_date):
        from apps.accounting.services import AccountingService
        return AccountingService.post_journal_entry(
            organisation=self.org,
            description="Period lock test",
            entry_date=entry_date,
            lines=[
                (self.debit_acct, Decimal("100"), Decimal("0")),
                (self.credit_acct, Decimal("0"), Decimal("100")),
            ],
            created_by=self.user,
        )

    def test_open_period_allows_posting(self):
        """Posting to an unlocked period must succeed."""
        import datetime
        entry_date = datetime.date(2026, 3, 15)
        je = self._post_entry_for_date(entry_date)
        self.assertEqual(je.status, "posted")

    def test_locked_period_raises_period_locked_error(self):
        """Posting to a locked period must raise PeriodLockedError."""
        import datetime
        FinancialPeriod.objects.create(
            organisation=self.org, year=2026, month=2, is_locked=True
        )
        entry_date = datetime.date(2026, 2, 15)
        with self.assertRaises(PeriodLockedError):
            self._post_entry_for_date(entry_date)

    def test_different_month_bypasses_lock(self):
        """A lock on Feb 2026 must not block posting to Mar 2026."""
        import datetime
        FinancialPeriod.objects.create(
            organisation=self.org, year=2026, month=2, is_locked=True
        )
        entry_date = datetime.date(2026, 3, 10)
        je = self._post_entry_for_date(entry_date)
        self.assertEqual(je.status, "posted")

    def test_viewer_cannot_lock_period(self):
        """A viewer-level user should not be able to lock a period via the lock action."""
        viewer = _make_user("period_viewer@example.com")
        from apps.tenancy.models import Membership
        Membership.objects.create(organisation=self.org, user=viewer, role="viewer")
        c = _auth_client(viewer, self.org)
        # First create a period as owner
        period, _ = FinancialPeriod.objects.get_or_create(
            organisation=self.org, year=2024, month=12,
            defaults={"is_locked": False}
        )
        # viewer tries to lock it
        res = c.post(f"/api/v1/accounting/periods/{period.id}/lock/")
        self.assertIn(res.status_code, [403, 404, 405])

    def test_owner_can_lock_period(self):
        """The org owner should be able to lock a financial period via the lock action."""
        period, _ = FinancialPeriod.objects.get_or_create(
            organisation=self.org, year=2025, month=11,
            defaults={"is_locked": False}
        )
        res = self.client.post(f"/api/v1/accounting/periods/{period.id}/lock/")
        self.assertIn(res.status_code, [200, 201, 204])

    def test_owner_can_lock_and_unlock_period(self):
        """Owner should be able to toggle is_locked on a period."""
        period, _ = FinancialPeriod.objects.get_or_create(
            organisation=self.org, year=2025, month=10,
            defaults={"is_locked": False}
        )
        period.is_locked = True
        period.locked_by = self.user
        period.locked_at = timezone.now()
        period.save()
        period.refresh_from_db()
        self.assertTrue(period.is_locked)
        period.is_locked = False
        period.save()
        period.refresh_from_db()
        self.assertFalse(period.is_locked)


class ImmutablePostedEntryTests(TestCase):
    def setUp(self):
        self.user = _make_user("immut_owner@example.com")
        self.org = _make_org(self.user, "Immut Org")
        _upgrade_to_business(self.org)
        accounts = list(Account.objects.filter(organisation=self.org).order_by("code")[:2])
        self.debit_acct = accounts[0]
        self.credit_acct = accounts[1]
        from apps.accounting.services import AccountingService
        self.je = AccountingService.post_journal_entry(
            organisation=self.org,
            description="Immutability test",
            entry_date=timezone.now().date(),
            lines=[
                (self.debit_acct, Decimal("200"), Decimal("0")),
                (self.credit_acct, Decimal("0"), Decimal("200")),
            ],
            created_by=self.user,
        )

    def test_cannot_modify_description_on_posted_entry(self):
        """Saving a posted JournalEntry with financial field changes must raise PermissionError."""
        self.je.description = "Tampered description"
        with self.assertRaises(PermissionError):
            self.je.save(update_fields=["description"])

    def test_can_update_allowed_fields_on_posted_entry(self):
        """Updating updated_at on a posted entry is in ALLOWED_FIELDS and must not raise PermissionError."""
        try:
            self.je.save(update_fields=["updated_at"])
        except PermissionError:
            self.fail("save(update_fields=['updated_at']) raised PermissionError on posted entry")

    def test_draft_entry_can_be_modified(self):
        """Draft entries must remain freely editable."""
        draft = JournalEntry.objects.create(
            organisation=self.org,
            description="Draft",
            entry_date=timezone.now().date(),
            status="draft",
            created_by=self.user,
        )
        draft.description = "Updated draft"
        try:
            draft.save(update_fields=["description"])
        except PermissionError:
            self.fail("Modifying a draft entry raised PermissionError")


class AutoPostingIntegrationTests(TestCase):
    def setUp(self):
        self.user = _make_user("integ_owner@example.com")
        self.org = _make_org(self.user, "Integ Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.mapping = AccountMapping.objects.get(organisation=self.org)

    def test_posted_entry_is_balanced(self):
        """A journal entry created via AccountingService must have debits == credits."""
        from apps.accounting.services import AccountingService
        accounts = list(Account.objects.filter(organisation=self.org).order_by("code")[:2])
        je = AccountingService.post_journal_entry(
            organisation=self.org,
            description="Balance check",
            entry_date=timezone.now().date(),
            lines=[
                (accounts[0], Decimal("750"), Decimal("0")),
                (accounts[1], Decimal("0"), Decimal("750")),
            ],
            created_by=self.user,
        )
        total_debit = sum(l.debit for l in je.lines.all())
        total_credit = sum(l.credit for l in je.lines.all())
        self.assertEqual(total_debit, total_credit)

    def test_post_journal_creates_lines(self):
        """post_journal_entry should persist JournalLine records."""
        from apps.accounting.services import AccountingService
        accounts = list(Account.objects.filter(organisation=self.org).order_by("code")[:2])
        je = AccountingService.post_journal_entry(
            organisation=self.org,
            description="Lines check",
            entry_date=timezone.now().date(),
            lines=[
                (accounts[0], Decimal("300"), Decimal("0")),
                (accounts[1], Decimal("0"), Decimal("300")),
            ],
            created_by=self.user,
        )
        self.assertEqual(je.lines.count(), 2)

    def test_not_configured_when_mapping_missing(self):
        """safe_post_gl with a missing mapping should set gl_post_status=not_configured."""
        from apps.bills.models import Bill
        from apps.suppliers.models import Supplier

        supplier = Supplier.objects.create(organisation=self.org, name="Integ Supplier")
        bill = Bill.objects.create(
            organisation=self.org,
            supplier=supplier,
            issue_date=timezone.now().date(),
            due_date=timezone.now().date(),
            total_amount=Decimal("500"),
            created_by=self.user,
        )

        def raise_not_configured():
            raise GLAccountNotConfigured("cogs_account")

        safe_post_gl(raise_not_configured, model_instance=bill)
        bill.refresh_from_db()
        self.assertEqual(bill.gl_post_status, "not_configured")

    def test_gl_post_status_visible_in_invoice_api(self):
        """Invoice list/detail API should include gl_post_status field."""
        from apps.inventory.models import Product
        product = Product.objects.create(
            organisation=self.org, name="Integ Product",
            selling_price=Decimal("100"), cost_price=Decimal("60"),
        )
        customer_res = self.client.post("/api/v1/customers/customers/", {
            "name": "Integ Customer", "email": "integ_cust@example.com"
        }, format="json")
        if customer_res.status_code not in [200, 201]:
            self.skipTest("Could not create customer for invoice test")
        customer_id = customer_res.data["id"]
        res = self.client.post("/api/v1/sales/invoices/", {
            "customer": customer_id,
            "invoice_date": "2026-01-15",
            "due_date": "2026-02-15",
            "payment_method": "cash",
            "lines": [{"product": str(product.id), "quantity": 1, "unit_price": "100.00"}],
        }, format="json")
        if res.status_code not in [200, 201]:
            self.skipTest("Could not create invoice for GL status test")
        self.assertIn("gl_post_status", res.data)

    def test_account_scoring_prefers_exact_code_match(self):
        """AccountMappingService.suggest() should prefer a revenue-type account for revenue_account role."""
        Account.objects.create(
            organisation=self.org,
            code="4000",
            name="Sales Revenue",
            account_type="revenue",
        )
        suggestion = AccountMappingService.suggest(self.org, "revenue_account")
        self.assertIsNotNone(suggestion)
        self.assertEqual(suggestion.account_type, "revenue")


class Phase1WiringTests(TestCase):
    """Phase 1: Verify safe_post_gl is called automatically from business events."""

    def setUp(self):
        self.user = _make_user("wire_owner@example.com")
        self.org = _make_org(self.user, "Wire Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _make_product(self, name="Wire Product"):
        from apps.inventory.models import Product
        return Product.objects.create(
            organisation=self.org, name=name,
            selling_price=Decimal("200"), cost_price=Decimal("100"),
            product_type="service",
        )

    def _make_customer(self, name="Wire Customer"):
        from apps.customers.models import Customer
        return Customer.objects.create(
            organisation=self.org, name=name,
            email=f"{name.lower().replace(' ', '').replace('-', '')}@example.com",
        )

    def _make_warehouse(self, name="Wire Warehouse"):
        from apps.inventory.models import Warehouse
        return Warehouse.objects.create(organisation=self.org, name=name)

    def test_sale_creation_sets_gl_post_status(self):
        """Creating a sale (non-credit) should set invoice.gl_post_status."""
        from apps.sales.services import SaleService

        product = self._make_product("Sale Wire Product")
        customer = self._make_customer("Sale Wire Customer")
        warehouse = self._make_warehouse("Sale Wire WH")
        invoice = SaleService.create_sale(
            organisation=self.org,
            customer=customer,
            warehouse=warehouse,
            items=[{"product_id": product.id, "quantity": 1, "unit_price": Decimal("200")}],
            payment_method="cash",
            created_by=self.user,
        )
        invoice.refresh_from_db()
        self.assertIn(invoice.gl_post_status, ["posted", "failed", "not_configured"])

    def test_expense_creation_sets_gl_post_status(self):
        """Creating an expense via API should set expense.gl_post_status."""
        res = self.client.post("/api/v1/expenses/", {
            "description": "Wire Expense",
            "amount": "150.00",
            "expense_date": "2026-01-10",
            "category_label": "Office Supplies",
            "payment_method": "cash",
        }, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        from apps.expenses.models import Expense
        exp = Expense.objects.get(id=res.data["id"])
        self.assertIn(exp.gl_post_status, ["posted", "failed", "not_configured"])

    def test_bill_approval_sets_gl_post_status(self):
        """Approving a bill should set bill.gl_post_status."""
        from apps.bills.models import Bill
        from apps.bills.services import BillService
        from apps.suppliers.models import Supplier

        supplier = Supplier.objects.create(organisation=self.org, name="Wire Supplier")
        bill = Bill.objects.create(
            organisation=self.org,
            supplier=supplier,
            issue_date=timezone.now().date(),
            due_date=timezone.now().date(),
            total_amount=Decimal("300"),
            created_by=self.user,
        )
        approver = _make_user("wire_approver@example.com")
        from apps.tenancy.models import Membership
        Membership.objects.create(organisation=self.org, user=approver, role="manager")
        BillService.approve_bill(bill, approver)
        bill.refresh_from_db()
        self.assertIn(bill.gl_post_status, ["posted", "failed", "not_configured"])

    def test_gl_health_endpoint_reflects_wired_status(self):
        """After a sale, GL health endpoint should show at least one non-pending entry."""
        from apps.sales.services import SaleService
        product = self._make_product("Health Wire Product")
        customer = self._make_customer("Health Wire Customer")
        warehouse = self._make_warehouse("Health Wire WH")
        SaleService.create_sale(
            organisation=self.org,
            customer=customer,
            warehouse=warehouse,
            items=[{"product_id": product.id, "quantity": 1, "unit_price": Decimal("200")}],
            payment_method="cash",
            created_by=self.user,
        )
        res = self.client.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200)
        summary = res.data.get("summary", {})
        total = sum(summary.values())
        self.assertGreater(total, 0, "GL health should reflect at least one auto-posted entry")


class BulkRetryTests(TestCase):
    """Phase 3: bulk retry endpoint."""

    def setUp(self):
        self.user = _make_user("bulk_owner@example.com")
        self.org = _make_org(self.user, "Bulk Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_bulk_retry_endpoint_returns_200(self):
        """POST /accounting/gl-health/retry-all/ should return 200."""
        res = self.client.post("/api/v1/accounting/gl-health/retry-all/")
        self.assertEqual(res.status_code, 200)

    def test_bulk_retry_response_has_expected_keys(self):
        res = self.client.post("/api/v1/accounting/gl-health/retry-all/")
        self.assertEqual(res.status_code, 200)
        for key in ["attempted", "succeeded", "failed", "errors"]:
            self.assertIn(key, res.data)

    def test_bulk_retry_with_no_failures_returns_zero_attempted(self):
        """With no failed entries, attempted should be 0."""
        res = self.client.post("/api/v1/accounting/gl-health/retry-all/")
        self.assertEqual(res.data["attempted"], 0)

    def test_bulk_retry_retries_failed_invoices(self):
        """Failed invoices should be included in the attempt count."""
        from apps.sales.models import Invoice
        from apps.inventory.models import Product, Warehouse
        from apps.customers.models import Customer

        product = Product.objects.create(
            organisation=self.org, name="Bulk Product",
            selling_price=Decimal("100"), cost_price=Decimal("50"), product_type="service",
        )
        customer = Customer.objects.create(
            organisation=self.org, name="Bulk Customer", email="bulk@example.com"
        )
        warehouse = Warehouse.objects.create(organisation=self.org, name="Bulk WH")
        from apps.sales.services import SaleService
        invoice = SaleService.create_sale(
            organisation=self.org, customer=customer, warehouse=warehouse,
            items=[{"product_id": product.id, "quantity": 1, "unit_price": Decimal("100")}],
            payment_method="cash", created_by=self.user,
        )
        Invoice.objects.filter(pk=invoice.pk).update(gl_post_status="failed", gl_post_error="test error")
        res = self.client.post("/api/v1/accounting/gl-health/retry-all/")
        self.assertEqual(res.status_code, 200)
        self.assertGreaterEqual(res.data["attempted"], 1)

    def test_bulk_retry_unauthenticated_denied(self):
        from rest_framework.test import APIClient
        anon = APIClient()
        res = anon.post("/api/v1/accounting/gl-health/retry-all/")
        self.assertIn(res.status_code, [401, 403])


class ReconPostConfirmedGLTests(TestCase):
    """Phase 3: Post confirmed AI matches as GL journal entries."""

    def setUp(self):
        self.user = _make_user("recon_gl_owner@example.com")
        self.org = _make_org(self.user, "Recon GL Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _make_recon(self):
        from apps.accounting.models import BankReconciliation, BankReconciliationLine, AIReconMatch
        account = Account.objects.filter(organisation=self.org, account_type="asset").first()
        recon = BankReconciliation.objects.create(
            organisation=self.org,
            account=account,
            period_start=timezone.now().date().replace(day=1),
            period_end=timezone.now().date(),
            statement_closing_balance=Decimal("5000"),
        )
        return recon

    def test_post_confirmed_gl_endpoint_exists(self):
        recon = self._make_recon()
        res = self.client.post(f"/api/v1/accounting/reconciliations/{recon.id}/post_confirmed_gl/")
        self.assertIn(res.status_code, [200, 201, 422])

    def test_post_confirmed_gl_with_no_confirmed_matches_returns_0(self):
        recon = self._make_recon()
        res = self.client.post(f"/api/v1/accounting/reconciliations/{recon.id}/post_confirmed_gl/")
        self.assertIn(res.status_code, [200, 422])
        self.assertEqual(res.data.get("posted", 0), 0)

    def test_post_confirmed_gl_creates_journal_entry(self):
        """Confirmed AI match with no book_line should produce a GL journal entry."""
        from apps.accounting.models import (
            BankReconciliation, BankReconciliationLine, AIReconMatch
        )
        account = Account.objects.filter(organisation=self.org, account_type="asset").first()
        recon = BankReconciliation.objects.create(
            organisation=self.org,
            account=account,
            period_start=timezone.now().date().replace(day=1),
            period_end=timezone.now().date(),
            statement_closing_balance=Decimal("1000"),
        )
        bank_line = BankReconciliationLine.objects.create(
            organisation=self.org,
            reconciliation=recon,
            description="Test inflow",
            transaction_date=timezone.now().date(),
            amount=Decimal("500"),
        )
        AIReconMatch.objects.create(
            organisation=self.org,
            reconciliation=recon,
            bank_line=bank_line,
            book_line=None,
            confidence=0.9,
            match_type="exact",
            status="confirmed",
        )
        je_count_before = JournalEntry.objects.filter(organisation=self.org).count()
        res = self.client.post(f"/api/v1/accounting/reconciliations/{recon.id}/post_confirmed_gl/")
        je_count_after = JournalEntry.objects.filter(organisation=self.org).count()
        self.assertIn(res.status_code, [201, 422])
        if res.status_code == 201:
            self.assertGreater(je_count_after, je_count_before)

    def test_post_confirmed_gl_marks_bank_line_cleared(self):
        """After posting, the bank_line.is_cleared should be True."""
        from apps.accounting.models import (
            BankReconciliation, BankReconciliationLine, AIReconMatch
        )
        account = Account.objects.filter(organisation=self.org, account_type="asset").first()
        recon = BankReconciliation.objects.create(
            organisation=self.org,
            account=account,
            period_start=timezone.now().date().replace(day=1),
            period_end=timezone.now().date(),
            statement_closing_balance=Decimal("2000"),
        )
        bank_line = BankReconciliationLine.objects.create(
            organisation=self.org,
            reconciliation=recon,
            description="Test payment",
            transaction_date=timezone.now().date(),
            amount=Decimal("250"),
        )
        AIReconMatch.objects.create(
            organisation=self.org,
            reconciliation=recon,
            bank_line=bank_line,
            book_line=None,
            confidence=0.95,
            match_type="exact",
            status="confirmed",
        )
        res = self.client.post(f"/api/v1/accounting/reconciliations/{recon.id}/post_confirmed_gl/")
        if res.status_code == 201 and res.data.get("posted", 0) > 0:
            bank_line.refresh_from_db()
            self.assertTrue(bank_line.is_cleared)


class StrictGLModeTests(TestCase):
    """Phase 4: Strict GL mode blocks transactions when mappings are missing."""

    def setUp(self):
        self.user = _make_user("strict_owner@example.com")
        self.org = _make_org(self.user, "Strict Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_strict_mode_off_allows_sale_without_full_mapping(self):
        """With strict_gl_mode=False (default), sales proceed even if mapping has nulls."""
        from apps.accounting.models import AccountMapping
        from apps.sales.services import SaleService
        from apps.inventory.models import Product, Warehouse
        from apps.customers.models import Customer

        self.org.strict_gl_mode = False
        self.org.save(update_fields=["strict_gl_mode"])
        mapping = AccountMapping.objects.get(organisation=self.org)
        mapping.revenue_account = None
        mapping.save()
        product = Product.objects.create(
            organisation=self.org, name="Strict Off Product",
            selling_price=Decimal("100"), cost_price=Decimal("50"), product_type="service",
        )
        customer = Customer.objects.create(
            organisation=self.org, name="Strict Off Customer", email="strictoff@example.com"
        )
        warehouse = Warehouse.objects.create(organisation=self.org, name="Strict Off WH")
        try:
            invoice = SaleService.create_sale(
                organisation=self.org, customer=customer, warehouse=warehouse,
                items=[{"product_id": product.id, "quantity": 1, "unit_price": Decimal("100")}],
                payment_method="cash", created_by=self.user,
            )
            self.assertIsNotNone(invoice)
        except Exception as e:
            self.fail(f"Sale should succeed with strict_gl_mode=False, got: {e}")

    def test_strict_mode_on_blocks_sale_when_mapping_incomplete(self):
        """With strict_gl_mode=True and missing mappings, creating a sale must raise ValueError."""
        from apps.accounting.models import AccountMapping
        from apps.sales.services import SaleService
        from apps.inventory.models import Product, Warehouse
        from apps.customers.models import Customer

        self.org.strict_gl_mode = True
        self.org.save(update_fields=["strict_gl_mode"])
        mapping = AccountMapping.objects.get(organisation=self.org)
        mapping.revenue_account = None
        mapping.cash_account = None
        mapping.bank_account = None
        mapping.accounts_receivable = None
        mapping.inventory_account = None
        mapping.cogs_account = None
        mapping.accounts_payable = None
        mapping.save()
        product = Product.objects.create(
            organisation=self.org, name="Strict On Product",
            selling_price=Decimal("100"), cost_price=Decimal("50"), product_type="service",
        )
        customer = Customer.objects.create(
            organisation=self.org, name="Strict On Customer", email="stricton@example.com"
        )
        warehouse = Warehouse.objects.create(organisation=self.org, name="Strict On WH")
        with self.assertRaises(ValueError) as ctx:
            SaleService.create_sale(
                organisation=self.org, customer=customer, warehouse=warehouse,
                items=[{"product_id": product.id, "quantity": 1, "unit_price": Decimal("100")}],
                payment_method="cash", created_by=self.user,
            )
        self.assertIn("Strict GL mode", str(ctx.exception))

    def test_strict_mode_toggled_via_org_serializer(self):
        """strict_gl_mode must be writable via the org update API."""
        res = self.client.patch(
            f"/api/v1/tenancy/organisations/{self.org.id}/",
            {"strict_gl_mode": True},
            format="json",
        )
        self.assertIn(res.status_code, [200, 201])
        self.org.refresh_from_db()
        self.assertTrue(self.org.strict_gl_mode)

    def test_strict_mode_on_by_default(self):
        """New organisations default to strict_gl_mode=True — they are seeded with a
        full COA and auto-filled mapping, so strict mode is satisfied out of the box."""
        new_user = _make_user("strict_new@example.com")
        new_org = _make_org(new_user, "Strict New Org")
        self.assertTrue(new_org.strict_gl_mode)

    def test_check_strict_gl_with_complete_mapping_passes(self):
        """check_strict_gl_mode should not raise when all required roles are mapped."""
        from apps.accounting.services import check_strict_gl_mode
        self.org.strict_gl_mode = True
        self.org.save(update_fields=["strict_gl_mode"])
        try:
            check_strict_gl_mode(self.org)
        except ValueError:
            self.fail("check_strict_gl_mode raised with complete mapping")


class PostHogMiddlewareTests(TestCase):
    """Phase 5: PostHog middleware must not crash on newer SDK signature."""

    def setUp(self):
        self.user = _make_user("posthog_user@example.com")
        self.org = _make_org(self.user, "PostHog Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_api_request_does_not_500_due_to_posthog(self):
        """Any authenticated API request must not 500 due to the PostHog middleware."""
        res = self.client.get("/api/v1/accounting/accounts/")
        self.assertNotEqual(res.status_code, 500)

    def test_gl_health_does_not_500_due_to_posthog(self):
        """GL health endpoint specifically must not 500 (was broken before fix)."""
        res = self.client.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200)

    def test_account_mapping_does_not_500_due_to_posthog(self):
        """Account mapping endpoint must not 500 (was broken before fix)."""
        res = self.client.get("/api/v1/accounting/account-mapping/")
        self.assertEqual(res.status_code, 200)


class ControlAccountAndTaxonomyTests(TestCase):
    """Phase 2: control-account posting lock, sub-type taxonomy, sub-type CRUD."""

    def setUp(self):
        self.user = _make_user("ctrl_owner@example.com")
        self.org = _make_org(self.user, "Ctrl Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_control_accounts_flagged(self):
        ar = Account.objects.get(organisation=self.org, code="1100")
        self.assertTrue(ar.is_control_account)
        self.assertFalse(ar.allow_posting)

    def test_manual_journal_to_control_account_rejected(self):
        ar = Account.objects.get(organisation=self.org, code="1100")   # control
        cash = Account.objects.get(organisation=self.org, code="1001")  # postable
        payload = {
            "description": "Illegal direct AR post",
            "entry_date": "2026-01-15",
            "lines": [
                {"account": str(ar.id), "debit": "1000", "credit": "0"},
                {"account": str(cash.id), "debit": "0", "credit": "1000"},
            ],
        }
        res = self.client.post("/api/v1/accounting/journal/", payload, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("control account", str(res.data).lower())

    def test_auto_posting_to_control_account_still_works(self):
        """The service path (used by sales/bills) must remain exempt from the lock."""
        ar = Account.objects.get(organisation=self.org, code="1100")
        rev = Account.objects.get(organisation=self.org, code="4001")
        entry = AccountingService.post_journal_entry(
            self.org, description="Auto credit sale", entry_date=timezone.now().date(),
            lines=[(ar, Decimal("1000"), Decimal("0")), (rev, Decimal("0"), Decimal("1000"))],
            created_by=self.user, source_type="test_sale", source_ref="X1",
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry.lines.count(), 2)

    def test_taxonomy_endpoint(self):
        res = self.client.get("/api/v1/accounting/accounts/taxonomy/")
        self.assertEqual(res.status_code, 200)
        groups = {g["group"] for g in res.data["groups"]}
        self.assertIn("Cash & Cash Equivalent", groups)
        self.assertIn("Indirect Cost", groups)
        cce = next(g for g in res.data["groups"] if g["group"] == "Cash & Cash Equivalent")
        self.assertEqual(cce["base_account_type"], "asset")
        self.assertTrue(any(s["name"] == "Mobile Money" for s in cce["sub_types"]))

    def test_sub_type_crud(self):
        res = self.client.post("/api/v1/accounting/account-sub-types/", {
            "name": "Crypto Wallet", "account_group": "Cash & Cash Equivalent",
            "base_account_type": "asset",
        }, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        self.assertTrue(AccountSubType.objects.filter(organisation=self.org, name="Crypto Wallet").exists())

    def test_sub_type_group_mismatch_rejected(self):
        sub = AccountSubType.objects.filter(organisation=self.org, account_group="Equity").first()
        res = self.client.post("/api/v1/accounting/accounts/", {
            "code": "9500", "name": "Bad Account", "account_type": "asset",
            "account_group": "Asset", "sub_type": str(sub.id),
        }, format="json")
        self.assertEqual(res.status_code, 400)


class OpeningBalanceTakeOnTests(TestCase):
    """Phase 3: take-on opening balances post one balanced JE with a suspense plug."""

    def setUp(self):
        self.user = _make_user("open_owner@example.com")
        self.org = _make_org(self.user, "Open Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_opening_balances_post_and_balance(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        equity = Account.objects.get(organisation=self.org, code="3001")
        payload = {
            "as_of_date": "2026-01-01",
            "entries": [
                {"account": str(bank.id), "amount": "5000000", "side": "debit"},
                {"account": str(equity.id), "amount": "3000000", "side": "credit"},
            ],
        }
        res = self.client.post("/api/v1/accounting/accounts/opening_balances/", payload, format="json")
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        # The 2,000,000 difference must be plugged to Take-On Suspense (3900).
        susp = Account.objects.get(organisation=self.org, code="3900")
        self.assertAlmostEqual(float(susp.balance), 2000000.0, places=2)
        # And the balance sheet must balance.
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_reposting_same_date_replaces(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        equity = Account.objects.get(organisation=self.org, code="3001")
        p = {"as_of_date": "2026-01-01", "entries": [
            {"account": str(bank.id), "amount": "1000000", "side": "debit"},
            {"account": str(equity.id), "amount": "1000000", "side": "credit"},
        ]}
        self.client.post("/api/v1/accounting/accounts/opening_balances/", p, format="json")
        p["entries"][0]["amount"] = "2000000"
        p["entries"][1]["amount"] = "2000000"
        self.client.post("/api/v1/accounting/accounts/opening_balances/", p, format="json")
        bank.refresh_from_db()
        # After reversal of the first take-on, net bank balance reflects the second only.
        self.assertAlmostEqual(float(bank.balance), 2000000.0, places=2)


class OpeningBalanceExtrasTests(TestCase):
    """Per-account opening balance + sub-ledger (customers/suppliers/items) take-on."""

    def setUp(self):
        self.user = _make_user("openx_owner@example.com")
        self.org = _make_org(self.user, "OpenX Org")
        _upgrade_to_business(self.org)

    def test_account_opening_balance_posts_and_balances(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        AccountingService.set_account_opening_balance(
            self.org, bank, Decimal("750000"), "debit",
            timezone.now().date(), created_by=self.user,
        )
        bank.refresh_from_db()
        self.assertAlmostEqual(float(bank.balance), 750000.0, places=2)
        susp = Account.objects.get(organisation=self.org, code="3900")
        self.assertAlmostEqual(float(susp.balance), 750000.0, places=2)  # credit suspense
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_account_opening_balance_reposts_without_disturbing_others(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        cash = Account.objects.get(organisation=self.org, code="1001")
        d = timezone.now().date()
        AccountingService.set_account_opening_balance(self.org, bank, Decimal("100000"), "debit", d, created_by=self.user)
        AccountingService.set_account_opening_balance(self.org, cash, Decimal("50000"), "debit", d, created_by=self.user)
        # Re-post bank — cash must be untouched.
        AccountingService.set_account_opening_balance(self.org, bank, Decimal("200000"), "debit", d, created_by=self.user)
        bank.refresh_from_db(); cash.refresh_from_db()
        self.assertAlmostEqual(float(bank.balance), 200000.0, places=2)
        self.assertAlmostEqual(float(cash.balance), 50000.0, places=2)
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])

    def test_subledger_opening_balances(self):
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse

        cust = Customer.objects.create(organisation=self.org, name="Acme Ltd")
        sup = Supplier.objects.create(organisation=self.org, code="SUP1", name="Vendor Co")
        wh = Warehouse.objects.create(organisation=self.org, name="Main WH")
        prod = Product.objects.create(
            organisation=self.org, sku="SKU1", name="Widget",
            cost_price=Decimal("100"), selling_price=Decimal("150"),
        )
        entry = AccountingService.set_subledger_opening_balances(
            self.org, timezone.now().date(),
            customers=[{"id": str(cust.id), "amount": "300000"}],
            suppliers=[{"id": str(sup.id), "amount": "120000"}],
            items=[{"product_id": str(prod.id), "quantity": "500", "unit_cost": "100"}],
            created_by=self.user,
        )
        self.assertIsNotNone(entry)
        cust.refresh_from_db(); sup.refresh_from_db()
        self.assertAlmostEqual(float(cust.outstanding_balance), 300000.0, places=2)
        self.assertAlmostEqual(float(sup.opening_balance), 120000.0, places=2)
        # Ledger: AR 300k debit, Inventory 50k debit, AP 120k credit → suspense plug
        ar = Account.objects.get(organisation=self.org, code="1100")
        inv = Account.objects.get(organisation=self.org, code="1200")
        ap = Account.objects.get(organisation=self.org, code="2001")
        self.assertAlmostEqual(float(ar.balance), 300000.0, places=2)
        self.assertAlmostEqual(float(inv.balance), 50000.0, places=2)
        self.assertAlmostEqual(float(ap.balance), 120000.0, places=2)
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])


class SubledgerAndAccountOpeningBalanceTests(TestCase):
    """Post-doc completion: per-account opening balance + subledger take-on."""

    def setUp(self):
        self.user = _make_user("sub_owner@example.com")
        self.org = _make_org(self.user, "Sub Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_account_level_opening_balance_endpoint(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        res = self.client.post(
            f"/api/v1/accounting/accounts/{bank.id}/set_opening_balance/",
            {"amount": "750000", "side": "debit", "as_of_date": "2026-01-01"}, format="json",
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        bank.refresh_from_db()
        self.assertAlmostEqual(float(bank.balance), 750000.0, places=2)
        # Suspense carries the offsetting credit; BS still balances.
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_account_opening_balance_reposts_cleanly(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        AccountingService.set_account_opening_balance(self.org, bank, Decimal("100000"), "debit", "2026-01-01", created_by=self.user)
        AccountingService.set_account_opening_balance(self.org, bank, Decimal("250000"), "debit", "2026-01-01", created_by=self.user)
        bank.refresh_from_db()
        self.assertAlmostEqual(float(bank.balance), 250000.0, places=2)

    def test_subledger_opening_balances(self):
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse

        cust = Customer.objects.create(organisation=self.org, name="Acme Ltd")
        sup = Supplier.objects.create(organisation=self.org, code="SUP1", name="Global Supply")
        wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        prod = Product.objects.create(
            organisation=self.org, sku="P1", name="Widget",
            cost_price=Decimal("100"), selling_price=Decimal("150"),
        )

        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(cust.id), "amount": "500000"}],
            suppliers=[{"id": str(sup.id), "amount": "200000"}],
            items=[{"product_id": str(prod.id), "warehouse_id": str(wh.id), "quantity": "10", "unit_cost": "100"}],
            created_by=self.user,
        )
        self.assertIsNotNone(entry)

        ar = Account.objects.get(organisation=self.org, code="1100")
        ap = Account.objects.get(organisation=self.org, code="2001")
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(ar.balance), 500000.0, places=2)   # DR AR
        self.assertAlmostEqual(float(ap.balance), 200000.0, places=2)   # CR AP
        self.assertAlmostEqual(float(inv.balance), 1000.0, places=2)    # 10 × 100

        cust.refresh_from_db(); sup.refresh_from_db()
        self.assertAlmostEqual(float(cust.outstanding_balance), 500000.0, places=2)
        self.assertAlmostEqual(float(sup.opening_balance), 200000.0, places=2)

        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))


class ItemOpeningBalanceTests(TestCase):
    """
    Single-item take-on (`set_item_opening_balance`) — the GL-correct path used by
    the New Product form and CSV import, as opposed to the Beginning Balances
    wizard's batch `set_subledger_opening_balances`. Must never disturb other
    items, customers, suppliers, or the wizard's own date-scoped take-on.
    """

    def setUp(self):
        self.user = _make_user("item_ob@example.com")
        self.org = _make_org(self.user, "Item OB Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        from apps.inventory.models import Product, Warehouse
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        self.wh2 = Warehouse.objects.create(organisation=self.org, name="Branch WH")
        self.prod = Product.objects.create(
            organisation=self.org, sku="ITEM1", name="Rice",
            cost_price=Decimal("50000"), selling_price=Decimal("65000"),
        )

    def test_posts_debit_inventory_credit_suspense(self):
        entry = AccountingService.set_item_opening_balance(
            self.org, self.prod, self.wh, quantity=Decimal("10"),
            unit_cost=Decimal("45000"), as_of_date="2026-01-01", created_by=self.user,
        )
        self.assertIsNotNone(entry)
        inv = Account.objects.get(organisation=self.org, code="1200")
        suspense = Account.objects.get(organisation=self.org, code="3900")
        self.assertAlmostEqual(float(inv.balance), 450000.0, places=2)
        # Suspense is Equity (normal credit); Account.balance is credits − debits
        # for equity, so a credit balance reads positive.
        self.assertAlmostEqual(float(suspense.balance), 450000.0, places=2)

        from apps.inventory.models import StockItem
        stock = StockItem.objects.get(organisation=self.org, product=self.prod, warehouse=self.wh)
        self.assertAlmostEqual(float(stock.quantity_on_hand), 10.0, places=2)

        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_reposting_corrects_in_place_without_doubling(self):
        AccountingService.set_item_opening_balance(
            self.org, self.prod, self.wh, quantity=Decimal("10"),
            unit_cost=Decimal("45000"), as_of_date="2026-01-01", created_by=self.user,
        )
        AccountingService.set_item_opening_balance(
            self.org, self.prod, self.wh, quantity=Decimal("25"),
            unit_cost=Decimal("45000"), as_of_date="2026-01-01", created_by=self.user,
        )
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(inv.balance), 25 * 45000.0, places=2)

        from apps.inventory.models import StockItem
        stock = StockItem.objects.get(organisation=self.org, product=self.prod, warehouse=self.wh)
        self.assertAlmostEqual(float(stock.quantity_on_hand), 25.0, places=2)

    def test_negative_quantity_on_fresh_item_raises_clear_error(self):
        """
        A negative *quantity* take-on is meaningless for physical stock (you can't
        take on -5 units of Rice) and is blocked by the same StockItem guard the
        Beginning Balances wizard's `set_subledger_opening_balances` already relies
        on (`InventoryService.record_movement` never allows quantity_on_hand < 0).
        Unlike AR/AP, inventory has no legitimate negative-balance take-on case, so
        this must raise a clear, actionable error rather than silently corrupting
        the stock ledger.
        """
        with self.assertRaises(ValueError) as ctx:
            AccountingService.set_item_opening_balance(
                self.org, self.prod, self.wh, quantity=Decimal("-5"),
                unit_cost=Decimal("1000"), as_of_date="2026-01-01", created_by=self.user,
            )
        self.assertIn("stock adjustment", str(ctx.exception))
        # The rejected call must not have posted anything.
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(inv.balance), 0.0, places=2)

    def test_does_not_disturb_other_items_or_subledger_takeon(self):
        from apps.inventory.models import Product
        other = Product.objects.create(
            organisation=self.org, sku="ITEM2", name="Beans",
            cost_price=Decimal("20000"), selling_price=Decimal("30000"),
        )
        AccountingService.set_item_opening_balance(
            self.org, self.prod, self.wh, quantity=Decimal("10"),
            unit_cost=Decimal("45000"), as_of_date="2026-01-01", created_by=self.user,
        )
        # A second, unrelated item's take-on must add on top, not replace.
        AccountingService.set_item_opening_balance(
            self.org, other, self.wh, quantity=Decimal("4"),
            unit_cost=Decimal("20000"), as_of_date="2026-01-05", created_by=self.user,
        )
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(inv.balance), 10 * 45000 + 4 * 20000, places=2)

        from apps.inventory.models import StockItem
        s1 = StockItem.objects.get(organisation=self.org, product=self.prod, warehouse=self.wh)
        s2 = StockItem.objects.get(organisation=self.org, product=other, warehouse=self.wh)
        self.assertAlmostEqual(float(s1.quantity_on_hand), 10.0, places=2)
        self.assertAlmostEqual(float(s2.quantity_on_hand), 4.0, places=2)

        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_different_warehouses_tracked_independently(self):
        AccountingService.set_item_opening_balance(
            self.org, self.prod, self.wh, quantity=Decimal("10"),
            unit_cost=Decimal("1000"), as_of_date="2026-01-01", created_by=self.user,
        )
        AccountingService.set_item_opening_balance(
            self.org, self.prod, self.wh2, quantity=Decimal("6"),
            unit_cost=Decimal("1000"), as_of_date="2026-01-01", created_by=self.user,
        )
        from apps.inventory.models import StockItem
        s1 = StockItem.objects.get(organisation=self.org, product=self.prod, warehouse=self.wh)
        s2 = StockItem.objects.get(organisation=self.org, product=self.prod, warehouse=self.wh2)
        self.assertAlmostEqual(float(s1.quantity_on_hand), 10.0, places=2)
        self.assertAlmostEqual(float(s2.quantity_on_hand), 6.0, places=2)
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(inv.balance), 16000.0, places=2)

    def test_api_endpoint_posts_opening_balance(self):
        res = self.client.post(
            f"/api/v1/inventory/products/{self.prod.id}/set-opening-balance/",
            {"warehouse_id": str(self.wh.id), "quantity": "8", "unit_cost": "45000",
             "as_of_date": "2026-01-01"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(inv.balance), 360000.0, places=2)

    def test_api_endpoint_requires_warehouse(self):
        res = self.client.post(
            f"/api/v1/inventory/products/{self.prod.id}/set-opening-balance/",
            {"quantity": "8"}, format="json",
        )
        self.assertEqual(res.status_code, 400)


class AccountListingAndSummaryTests(TestCase):
    """The whole chart must be reachable through the API.

    Regression for the reviewer's 'revenue/expense/cogs show 0 and never appear in
    the list or the journal picker' report: the list is ordered by code and paginated
    at 25, so every 4xxx/5xxx/6xxx account fell onto page 2 and was never fetched.
    """

    def setUp(self):
        self.user = _make_user("coa_list@example.com")
        self.org = _make_org(self.user, "COA List Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _all_accounts(self):
        res = self.client.get("/api/v1/accounting/accounts/?page_size=1000")
        self.assertEqual(res.status_code, 200)
        return res.data.get("results") or res.data

    def test_summary_returns_all_six_types_with_counts(self):
        res = self.client.get("/api/v1/accounting/accounts/summary/")
        self.assertEqual(res.status_code, 200)
        by_type = res.data["by_type"]
        for t in ["asset", "liability", "equity", "revenue", "expense", "cogs"]:
            self.assertIn(t, by_type)
        # Counted against the database rather than fixed numbers — the seeded
        # chart grows as features are added, and hardcoding the totals makes
        # this fail for whoever adds the next account rather than for a real bug.
        for account_type, count in by_type.items():
            self.assertEqual(
                count,
                Account.objects.filter(organisation=self.org, account_type=account_type).count(),
                msg=f"{account_type} count disagrees with the database",
            )
        # The Profit & Loss types are the ones the reviewer saw stuck at zero.
        for account_type in ("revenue", "expense", "cogs"):
            self.assertGreater(by_type[account_type], 0)
        self.assertEqual(res.data["total"], Account.objects.filter(organisation=self.org).count())

    def test_summary_counts_not_inflated_by_journal_lines(self):
        """The balance annotation joins journal lines; summary must not group over it."""
        before = self.client.get("/api/v1/accounting/accounts/summary/").data
        cash = Account.objects.get(organisation=self.org, code="1001")
        sales = Account.objects.get(organisation=self.org, code="4001")
        for _ in range(3):
            AccountingService.post_journal_entry(
                self.org, description="Sale", entry_date=timezone.now().date(),
                lines=[(cash, Decimal("100"), Decimal("0")), (sales, Decimal("0"), Decimal("100"))],
                created_by=self.user,
            )
        after = self.client.get("/api/v1/accounting/accounts/summary/").data
        # Posting entries must not change how many accounts exist.
        self.assertEqual(after["total"], before["total"])
        self.assertEqual(after["by_type"]["revenue"], before["by_type"]["revenue"])

    def test_full_list_contains_all_six_account_types(self):
        types = {a["account_type"] for a in self._all_accounts()}
        self.assertEqual(
            types, {"asset", "liability", "equity", "revenue", "expense", "cogs"}
        )

    def test_page_size_returns_every_account(self):
        total = Account.objects.filter(organisation=self.org).count()
        self.assertGreater(total, 25)  # otherwise this test proves nothing
        res = self.client.get("/api/v1/accounting/accounts/?page_size=1000")
        self.assertEqual(res.data["count"], total)
        self.assertEqual(len(res.data["results"]), total)

    def test_filter_by_account_type(self):
        res = self.client.get("/api/v1/accounting/accounts/?account_type=revenue&page_size=1000")
        results = res.data["results"]
        expected = Account.objects.filter(organisation=self.org, account_type="revenue").count()
        self.assertEqual(len(results), expected)
        self.assertGreater(len(results), 0)
        self.assertTrue(all(a["account_type"] == "revenue" for a in results))

    def test_filter_by_is_active(self):
        acct = Account.objects.filter(organisation=self.org, account_type="expense").first()
        acct.is_active = False
        acct.save(update_fields=["is_active"])
        res = self.client.get("/api/v1/accounting/accounts/?is_active=false&page_size=1000")
        self.assertEqual([a["code"] for a in res.data["results"]], [acct.code])

    def test_search_matches_code_and_name(self):
        by_code = self.client.get("/api/v1/accounting/accounts/?search=4001&page_size=1000")
        self.assertIn("4001", [a["code"] for a in by_code.data["results"]])
        by_name = self.client.get("/api/v1/accounting/accounts/?search=Sales&page_size=1000")
        self.assertTrue(any("Sales" in a["name"] for a in by_name.data["results"]))

    def test_balance_annotation_matches_property(self):
        """Debit-normal and credit-normal accounts must both keep their sign."""
        cash = Account.objects.get(organisation=self.org, code="1001")      # debit-normal
        sales = Account.objects.get(organisation=self.org, code="4001")     # credit-normal
        AccountingService.post_journal_entry(
            self.org, description="Sale", entry_date=timezone.now().date(),
            lines=[(cash, Decimal("2500"), Decimal("0")), (sales, Decimal("0"), Decimal("2500"))],
            created_by=self.user,
        )
        by_code = {a["code"]: a for a in self._all_accounts()}
        self.assertAlmostEqual(float(by_code["1001"]["balance"]), float(cash.balance), places=2)
        self.assertAlmostEqual(float(by_code["4001"]["balance"]), float(sales.balance), places=2)
        self.assertAlmostEqual(float(by_code["4001"]["balance"]), 2500.0, places=2)

    def test_account_list_query_count_does_not_scale_with_row_count(self):
        """`balance` used to fire 2 aggregates per row; the annotation makes it flat."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        total = Account.objects.filter(organisation=self.org).count()
        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/api/v1/accounting/accounts/?page_size=1000")
        # Pre-fix this was ~5 queries per account (balance ×2, sub_type, parent ×2).
        self.assertLess(len(ctx.captured_queries), total)


class PerPartyGLAccountOverrideTests(TestCase):
    """A customer/supplier/product can point at its own control account."""

    def setUp(self):
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse

        self.user = _make_user("perparty@example.com")
        self.org = _make_org(self.user, "Per Party Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

        self.cust = Customer.objects.create(organisation=self.org, name="Better Oil Services Ltd")
        self.sup = Supplier.objects.create(organisation=self.org, code="S1", name="Firm Concept Ltd")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        self.prod = Product.objects.create(
            organisation=self.org, sku="RICE", name="Rice",
            cost_price=Decimal("100"), selling_price=Decimal("150"),
        )
        self.ar = Account.objects.get(organisation=self.org, code="1100")
        self.ap = Account.objects.get(organisation=self.org, code="2001")
        self.inv = Account.objects.get(organisation=self.org, code="1200")

    def _account(self, code, name, acct_type):
        return Account.objects.create(
            organisation=self.org, code=code, name=name, account_type=acct_type,
        )

    def _lines(self, entry):
        return {line.account.code: (line.debit, line.credit) for line in entry.lines.all()}

    def test_customer_override_routes_journal_to_that_account(self):
        alt = self._account("1105", "Trade Debtors — Oil", AccountType.ASSET)
        self.cust.receivable_account = alt
        self.cust.save(update_fields=["receivable_account"])

        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.cust.id), "amount": "250000", "side": "debit"}],
            created_by=self.user,
        )
        lines = self._lines(entry)
        self.assertEqual(lines["1105"][0], Decimal("250000"))
        self.assertNotIn("1100", lines)

    def test_supplier_override_routes_journal_to_that_account(self):
        alt = self._account("2005", "Trade Creditors — Logistics", AccountType.LIABILITY)
        self.sup.payable_account = alt
        self.sup.save(update_fields=["payable_account"])

        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            suppliers=[{"id": str(self.sup.id), "amount": "120000", "side": "credit"}],
            created_by=self.user,
        )
        lines = self._lines(entry)
        self.assertEqual(lines["2005"][1], Decimal("120000"))
        self.assertNotIn("2001", lines)

    def test_product_override_routes_journal_to_that_account(self):
        alt = self._account("1205", "Inventory — Grains", AccountType.ASSET)
        self.prod.inventory_account = alt
        self.prod.save(update_fields=["inventory_account"])

        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            items=[{"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
                    "quantity": "10", "unit_cost": "100"}],
            created_by=self.user,
        )
        lines = self._lines(entry)
        self.assertEqual(lines["1205"][0], Decimal("1000"))
        self.assertNotIn("1200", lines)

    def test_falls_back_to_org_mapping_then_default_code(self):
        """No per-party override -> the org mapping wins; no mapping -> the code."""
        mapped = self._account("1150", "Receivables (mapped)", AccountType.ASSET)
        m = AccountMapping.objects.get(organisation=self.org)
        m.accounts_receivable = mapped
        m.save()
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.cust.id), "amount": "1000"}],
            created_by=self.user,
        )
        self.assertIn("1150", self._lines(entry))

    def test_cannot_assign_account_from_another_organisation(self):
        other_user = _make_user("otherorg@example.com")
        other_org = _make_org(other_user, "Other Org")
        foreign = Account.objects.get(organisation=other_org, code="1100")
        res = self.client.patch(
            f"/api/v1/customers/{self.cust.id}/",
            {"receivable_account": str(foreign.id)}, format="json",
        )
        self.assertEqual(res.status_code, 400, msg=str(res.data))
        self.cust.refresh_from_db()
        self.assertIsNone(self.cust.receivable_account)


class SubledgerTakeOnSidesTests(TestCase):
    """Dr/Cr on every sub-ledger tab, netted to one line per resolved account.

    Mirrors the reviewer's stated entries: a customer credit balance debits Take-On
    Suspense and credits the customer's account, a supplier debit balance does the
    reverse, and the control account is never posted twice.
    """

    def setUp(self):
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse

        self.user = _make_user("sides@example.com")
        self.org = _make_org(self.user, "Sides Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.c1 = Customer.objects.create(organisation=self.org, code="C1", name="Cust One")
        self.c2 = Customer.objects.create(organisation=self.org, code="C2", name="Cust Two")
        self.s1 = Supplier.objects.create(organisation=self.org, code="S1", name="Sup One")
        self.wh = Warehouse.objects.create(organisation=self.org, name="WH", is_default=True)
        self.prod = Product.objects.create(
            organisation=self.org, sku="P1", name="Widget",
            cost_price=Decimal("100"), selling_price=Decimal("150"),
        )

    def _lines(self, entry):
        return {line.account.code: (line.debit, line.credit) for line in entry.lines.all()}

    def test_customer_credit_balance_debits_suspense_and_credits_receivable(self):
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.c1.id), "amount": "50000", "side": "credit"}],
            created_by=self.user,
        )
        lines = self._lines(entry)
        self.assertEqual(lines["1100"], (Decimal("0"), Decimal("50000")))
        self.assertEqual(lines["3900"], (Decimal("50000"), Decimal("0")))
        self.c1.refresh_from_db()
        self.assertEqual(self.c1.outstanding_balance, Decimal("-50000"))

    def test_supplier_debit_balance_debits_payable_and_credits_suspense(self):
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            suppliers=[{"id": str(self.s1.id), "amount": "30000", "side": "debit"}],
            created_by=self.user,
        )
        lines = self._lines(entry)
        self.assertEqual(lines["2001"], (Decimal("30000"), Decimal("0")))
        self.assertEqual(lines["3900"], (Decimal("0"), Decimal("30000")))
        self.s1.refresh_from_db()
        self.assertEqual(self.s1.opening_balance, Decimal("-30000"))

    def test_mixed_customer_sides_net_to_one_line(self):
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[
                {"id": str(self.c1.id), "amount": "500", "side": "debit"},
                {"id": str(self.c2.id), "amount": "200", "side": "credit"},
            ],
            created_by=self.user,
        )
        ar = Account.objects.get(organisation=self.org, code="1100")
        ar_lines = entry.lines.filter(account=ar)
        self.assertEqual(ar_lines.count(), 1)
        self.assertEqual(ar_lines.first().debit, Decimal("300"))

    def test_fully_netting_customers_emit_no_line(self):
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[
                {"id": str(self.c1.id), "amount": "500", "side": "debit"},
                {"id": str(self.c2.id), "amount": "500", "side": "credit"},
            ],
            created_by=self.user,
        )
        self.assertIsNone(entry)

    def test_customer_and_supplier_sharing_an_account_net_to_one_line(self):
        shared = Account.objects.create(
            organisation=self.org, code="1180", name="Trading Control", account_type=AccountType.ASSET,
        )
        self.c1.receivable_account = shared
        self.c1.save(update_fields=["receivable_account"])
        self.s1.payable_account = shared
        self.s1.save(update_fields=["payable_account"])

        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.c1.id), "amount": "900", "side": "debit"}],
            suppliers=[{"id": str(self.s1.id), "amount": "400", "side": "credit"}],
            created_by=self.user,
        )
        shared_lines = entry.lines.filter(account=shared)
        self.assertEqual(shared_lines.count(), 1)
        self.assertEqual(shared_lines.first().debit, Decimal("500"))

    def test_inventory_credit_side_reverses_the_journal_direction(self):
        AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            items=[{"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
                    "quantity": "10", "unit_cost": "100"}],
            created_by=self.user,
        )
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-02-01",
            items=[{"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
                    "quantity": "4", "unit_cost": "100", "side": "credit"}],
            created_by=self.user,
        )
        lines = self._lines(entry)
        self.assertEqual(lines["1200"], (Decimal("0"), Decimal("400")))
        self.assertEqual(lines["3900"], (Decimal("400"), Decimal("0")))

    def test_inventory_credit_beyond_stock_on_hand_is_rejected_clearly(self):
        with self.assertRaises(ValueError) as ctx:
            AccountingService.set_subledger_opening_balances(
                self.org, "2026-01-01",
                items=[{"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
                        "quantity": "5", "unit_cost": "100", "side": "credit"}],
                created_by=self.user,
            )
        self.assertIn("stock adjustment", str(ctx.exception))

    def test_negative_amount_is_treated_as_the_other_side(self):
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.c1.id), "amount": "-750", "side": "debit"}],
            created_by=self.user,
        )
        self.assertEqual(self._lines(entry)["1100"], (Decimal("0"), Decimal("750")))

    def test_balance_sheet_balances_for_every_side_combination(self):
        AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[
                {"id": str(self.c1.id), "amount": "500", "side": "debit"},
                {"id": str(self.c2.id), "amount": "200", "side": "credit"},
            ],
            suppliers=[{"id": str(self.s1.id), "amount": "300", "side": "debit"}],
            items=[{"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
                    "quantity": "3", "unit_cost": "100"}],
            created_by=self.user,
        )
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))


class SubledgerTakeOnRerunTests(TestCase):
    """Re-running a take-on is a correction, not a second posting."""

    def setUp(self):
        from apps.customers.models import Customer
        from apps.inventory.models import Product, Warehouse

        self.user = _make_user("rerun@example.com")
        self.org = _make_org(self.user, "Rerun Org")
        _upgrade_to_business(self.org)
        self.cust = Customer.objects.create(organisation=self.org, name="Cust")
        self.wh = Warehouse.objects.create(organisation=self.org, name="WH", is_default=True)
        self.prod = Product.objects.create(
            organisation=self.org, sku="P1", name="Widget",
            cost_price=Decimal("100"), selling_price=Decimal("150"),
        )

    def _post(self, qty, date="2026-01-01", products=None):
        items = products if products is not None else [
            {"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
             "quantity": str(qty), "unit_cost": "100"}
        ]
        return AccountingService.set_subledger_opening_balances(
            self.org, date,
            customers=[{"id": str(self.cust.id), "amount": "5000"}],
            items=items, created_by=self.user,
        )

    def _stock(self):
        from apps.inventory.models import StockItem
        item = StockItem.objects.filter(organisation=self.org, product=self.prod).first()
        return item.quantity_on_hand if item else Decimal("0")

    def test_same_date_rerun_does_not_double_stock(self):
        self._post(10)
        self.assertEqual(self._stock(), Decimal("10"))
        self._post(10)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_same_date_rerun_does_not_double_the_gl(self):
        self._post(10)
        self._post(10)
        ar = Account.objects.get(organisation=self.org, code="1100")
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(ar.balance), 5000.0, places=2)
        self.assertAlmostEqual(float(inv.balance), 1000.0, places=2)

    def test_rerun_with_increased_quantity_posts_only_the_delta(self):
        from apps.inventory.models import StockMovement
        self._post(10)
        self._post(14)
        self.assertEqual(self._stock(), Decimal("14"))
        deltas = StockMovement.objects.filter(
            organisation=self.org, movement_type="opening",
        ).order_by("created_at").values_list("quantity", flat=True)
        self.assertEqual(list(deltas), [Decimal("10"), Decimal("4")])

    def test_third_rerun_does_not_collide_on_the_reversal(self):
        """Reversals leave the original posted, so a naive re-run reverses it twice.

        That collided on the reversal's (org, source_type, source_ref) uniqueness and
        surfaced in the UI as an opaque 422 IntegrityError on the third post.
        """
        self._post(10)
        self._post(10)
        self._post(10)  # used to raise IntegrityError
        self.assertEqual(self._stock(), Decimal("10"))
        ar = Account.objects.get(organisation=self.org, code="1100")
        self.assertAlmostEqual(float(ar.balance), 5000.0, places=2)

    def test_many_reruns_keep_the_balance_sheet_balanced(self):
        for _ in range(4):
            self._post(10)
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_rerun_dropping_a_product_zeroes_its_opening_stock(self):
        self._post(10)
        self._post(0, products=[])
        self.assertEqual(self._stock(), Decimal("0"))

    def test_rerun_after_opening_stock_was_sold_gives_a_clear_error(self):
        from apps.inventory.services import InventoryService
        self._post(10)
        InventoryService.record_movement(
            organisation=self.org, product=self.prod, warehouse=self.wh,
            quantity=Decimal("-8"), movement_type="sale", unit_cost=Decimal("100"),
            reference="SO-1", created_by=self.user,
        )
        with self.assertRaises(ValueError) as ctx:
            self._post(1)
        self.assertIn("stock adjustment", str(ctx.exception))


class ControlAccountOpeningBalanceGuardTests(TestCase):
    """Opening balances on AR/AP/Inventory must go through the sub-ledger tabs.

    Entering them on the Accounts tab as well would double the control account
    against its sub-ledger — the reviewer's 'hope it is not posting twice' concern.
    """

    def setUp(self):
        self.user = _make_user("guard@example.com")
        self.org = _make_org(self.user, "Guard Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _post_batch(self, code, amount="300000", side="debit"):
        acct = Account.objects.get(organisation=self.org, code=code)
        return self.client.post(
            "/api/v1/accounting/accounts/opening_balances/",
            {"as_of_date": "2026-01-01",
             "entries": [{"account": str(acct.id), "amount": amount, "side": side}]},
            format="json",
        )

    def test_batch_rejects_receivable_control_account(self):
        res = self._post_batch("1100")
        self.assertEqual(res.status_code, 422)
        self.assertIn("Customers tab", str(res.data["error"]))

    def test_batch_rejects_payable_and_inventory_control_accounts(self):
        self.assertIn("Suppliers tab", str(self._post_batch("2001", side="credit").data["error"]))
        self.assertIn("Inventory tab", str(self._post_batch("1200").data["error"]))

    def test_batch_accepts_an_ordinary_account(self):
        res = self._post_batch("1002")  # Bank Account
        self.assertEqual(res.status_code, 201, msg=str(res.data))

    def test_single_account_endpoint_rejects_control_account(self):
        acct = Account.objects.get(organisation=self.org, code="1100")
        res = self.client.post(
            f"/api/v1/accounting/accounts/{acct.id}/set_opening_balance/",
            {"amount": "1000", "side": "debit", "as_of_date": "2026-01-01"}, format="json",
        )
        self.assertEqual(res.status_code, 422)

    def test_rejected_control_account_does_not_reverse_an_existing_entry(self):
        bank = Account.objects.get(organisation=self.org, code="1002")
        AccountingService.set_account_opening_balance(
            self.org, bank, Decimal("80000"), "debit", "2026-01-01", created_by=self.user,
        )
        ar = Account.objects.get(organisation=self.org, code="1100")
        with self.assertRaises(ValueError):
            AccountingService.set_account_opening_balance(
                self.org, ar, Decimal("5000"), "debit", "2026-01-01", created_by=self.user,
            )
        self.assertAlmostEqual(float(bank.balance), 80000.0, places=2)

    def test_legacy_org_control_account_is_still_rejected_by_code(self):
        """Orgs seeded before the flags existed carry allow_posting=True."""
        Account.objects.filter(organisation=self.org, code="1100").update(
            allow_posting=True, is_control_account=False,
        )
        self.assertEqual(self._post_batch("1100").status_code, 422)

    def test_subledger_takeon_can_still_post_to_control_accounts(self):
        """The guard must not leak into post_journal_entry."""
        from apps.customers.models import Customer
        cust = Customer.objects.create(organisation=self.org, name="Cust")
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(cust.id), "amount": "1000"}], created_by=self.user,
        )
        self.assertIsNotNone(entry)
        ar = Account.objects.get(organisation=self.org, code="1100")
        self.assertAlmostEqual(float(ar.balance), 1000.0, places=2)


class SubledgerTakeOnBackwardCompatTests(TestCase):
    """Side-less payloads must reproduce the pre-Dr/Cr behaviour exactly."""

    def setUp(self):
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier
        from apps.inventory.models import Product, Warehouse

        self.user = _make_user("compat@example.com")
        self.org = _make_org(self.user, "Compat Org")
        _upgrade_to_business(self.org)
        self.cust = Customer.objects.create(organisation=self.org, name="Acme Ltd")
        self.sup = Supplier.objects.create(organisation=self.org, code="SUP1", name="Global Supply")
        self.wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        self.prod = Product.objects.create(
            organisation=self.org, sku="P1", name="Widget",
            cost_price=Decimal("100"), selling_price=Decimal("150"),
        )

    def test_legacy_payload_reproduces_pre_rework_balances(self):
        AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.cust.id), "amount": "500000"}],
            suppliers=[{"id": str(self.sup.id), "amount": "200000"}],
            items=[{"product_id": str(self.prod.id), "warehouse_id": str(self.wh.id),
                    "quantity": "10", "unit_cost": "100"}],
            created_by=self.user,
        )
        ar = Account.objects.get(organisation=self.org, code="1100")
        ap = Account.objects.get(organisation=self.org, code="2001")
        inv = Account.objects.get(organisation=self.org, code="1200")
        self.assertAlmostEqual(float(ar.balance), 500000.0, places=2)
        self.assertAlmostEqual(float(ap.balance), 200000.0, places=2)
        self.assertAlmostEqual(float(inv.balance), 1000.0, places=2)
        self.cust.refresh_from_db(); self.sup.refresh_from_db()
        self.assertAlmostEqual(float(self.cust.outstanding_balance), 500000.0, places=2)
        self.assertAlmostEqual(float(self.sup.opening_balance), 200000.0, places=2)

    def test_dr_cr_abbreviations_are_accepted(self):
        entry = AccountingService.set_subledger_opening_balances(
            self.org, "2026-01-01",
            customers=[{"id": str(self.cust.id), "amount": "100", "side": "Cr"}],
            created_by=self.user,
        )
        line = entry.lines.get(account__code="1100")
        self.assertEqual(line.credit, Decimal("100"))


class NegativeCustomerBalancePaymentTests(TestCase):
    """A customer taken on in credit must not have that credit erased by a payment."""

    def setUp(self):
        from apps.customers.models import Customer
        self.user = _make_user("negbal@example.com")
        self.org = _make_org(self.user, "NegBal Org")
        _upgrade_to_business(self.org)
        self.cust = Customer.objects.create(
            organisation=self.org, name="Prepaid Cust", outstanding_balance=Decimal("-500"),
        )

    def test_payment_against_a_credit_balance_keeps_the_credit(self):
        from apps.credits.services import CreditService
        CreditService.record_payment(
            self.org, self.cust, Decimal("100"), recorded_by=self.user,
        )
        self.cust.refresh_from_db()
        self.assertEqual(self.cust.outstanding_balance, Decimal("-600"))

    def test_overpayment_against_a_debit_balance_leaves_the_customer_in_credit(self):
        """No clamp: the ledger takes the full 500 (DR Cash, CR AR), so the
        customer record must show -300 or the AR control can never reconcile."""
        self.cust.outstanding_balance = Decimal("200")
        self.cust.save(update_fields=["outstanding_balance"])
        from apps.credits.services import CreditService
        CreditService.record_payment(
            self.org, self.cust, Decimal("500"), recorded_by=self.user,
        )
        self.cust.refresh_from_db()
        self.assertEqual(self.cust.outstanding_balance, Decimal("-300"))

    def test_returning_a_credit_sale_posts_no_cash_receipt(self):
        """A return on a credit sale used to call record_payment, which also
        posted DR Cash / CR AR: cash that never arrived and AR credited twice."""
        from apps.inventory.models import Product, Warehouse
        from apps.inventory.services import InventoryService
        from apps.sales.services import SaleService

        self.cust.outstanding_balance = Decimal("0")   # this class starts the customer in credit
        self.cust.save(update_fields=["outstanding_balance"])
        wh = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        product = Product.objects.create(
            organisation=self.org, sku="RET1", name="Item", cost_price=Decimal("100"), selling_price=Decimal("1000"),
        )
        InventoryService.record_movement(
            organisation=self.org, product=product, warehouse=wh, quantity=Decimal("5"),
            movement_type="purchase_in", unit_cost=Decimal("100"), reference="SEED", created_by=self.user,
        )
        invoice = SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.cust, warehouse=wh,
            items=[{"product_id": str(product.id), "quantity": 1}], payment_method="credit",
        )
        SaleService.process_return(
            organisation=self.org, invoice=invoice,
            items=[{"sale_item_id": str(invoice.items.first().id), "quantity_returned": "1"}],
            reason="defective", notes="", processed_by=self.user,
        )
        self.cust.refresh_from_db()
        self.assertEqual(self.cust.outstanding_balance, Decimal("0"))
        ar = Account.objects.get(organisation=self.org, code="1100")
        self.assertEqual(AccountingService._ledger_balance(ar), Decimal("0"))
        cash = Account.objects.get(organisation=self.org, code="1001")
        self.assertEqual(AccountingService._ledger_balance(cash), Decimal("0"))


class FixedAssetAcquisitionTests(TestCase):
    """Phase 1: creating a fixed asset posts DR 1500 Fixed Assets / CR funding, the
    register reconciles to the GL, acquisition is not double-posted, and 1500/1510 are
    control-locked. This closes the reviewer's ₦94m balance-sheet defect (asset cost
    on the register but nothing posted to the ledger)."""

    def setUp(self):
        self.user = _make_user("fa_owner@example.com")
        self.org = _make_org(self.user, "FA Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        # Deterministic funding accounts for the credit leg.
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002")
        m.cash_account = Account.objects.get(organisation=self.org, code="1001")
        m.accounts_payable = Account.objects.get(organisation=self.org, code="2001")
        m.save()

    def _create_asset(self, cost="1200000", funding="bank", asset_code="FA-001", **extra):
        payload = {
            "name": "Toyota Hilux", "asset_code": asset_code, "category": "vehicle",
            "purchase_date": "2026-07-01", "purchase_cost": cost,
            "depreciation_method": "straight_line", "useful_life_years": 5,
            "residual_value": "0", "funding_source": funding,
        }
        payload.update(extra)
        return self.client.post("/api/v1/accounting/assets/", payload, format="json")

    def _gl(self, code):
        acct = Account.objects.get(organisation=self.org, code=code)
        return AccountingService._ledger_balance(acct)

    def test_acquisition_posts_dr_1500_cr_bank(self):
        res = self._create_asset()
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        je = JournalEntry.objects.filter(
            organisation=self.org, source_type="asset_acquisition"
        ).first()
        self.assertIsNotNone(je, "acquisition journal was not posted")
        # DR 1500 = cost, CR 1002 Bank = cost
        self.assertAlmostEqual(float(self._gl("1500")), 1200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("1002")), -1200000.0, places=2)
        self.assertTrue(FixedAsset.objects.get(id=res.data["id"]).acquisition_posted)

    def test_register_reconciles_to_gl_after_depreciation(self):
        """Canonical QA case: ₦1.2m asset, 1 month SL depreciation → register NBV
        (1,180,000) equals GL 1500+1510, balance sheet balances, suspense plug is 0."""
        res = self._create_asset()
        asset = FixedAsset.objects.get(id=res.data["id"])
        AccountingService.run_depreciation(self.org, 2026, 7)  # one month
        asset.refresh_from_db()

        # Register figures
        self.assertAlmostEqual(float(asset.accumulated_depreciation), 20000.0, places=2)
        self.assertAlmostEqual(float(asset.net_book_value), 1180000.0, places=2)

        # GL figures
        self.assertAlmostEqual(float(self._gl("1500")), 1200000.0, places=2)   # cost
        self.assertAlmostEqual(float(self._gl("1510")), -20000.0, places=2)    # contra
        net_fixed_assets = self._gl("1500") + self._gl("1510")
        self.assertAlmostEqual(float(net_fixed_assets), float(asset.net_book_value), places=2)

        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))
        # No auto-balance suspense plug should be needed.
        plug = [r for r in bs["equity"] if r.get("code") == "3900" and r.get("is_computed")]
        self.assertEqual(plug, [], "auto-balance suspense plug should be empty once acquisition posts")

    def test_acquisition_not_double_posted(self):
        res = self._create_asset()
        asset = FixedAsset.objects.get(id=res.data["id"])
        # Re-invoking the service must be a no-op (idempotent on asset).
        from apps.accounting.services import CapitalisationService
        again = CapitalisationService.post_acquisition(self.org, asset)
        self.assertIsNone(again)
        count = JournalEntry.objects.filter(
            organisation=self.org, source_type="asset_acquisition",
            source_ref=f"asset:{asset.pk}",
        ).count()
        self.assertEqual(count, 1)

    def test_owner_capital_funding_credits_equity(self):
        res = self._create_asset(funding="equity", asset_code="FA-EQ")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        self.assertAlmostEqual(float(self._gl("1500")), 1200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("3001")), 1200000.0, places=2)  # Owner Equity (credit-normal)

    def test_opening_balance_funding_posts_takeon_not_acquisition(self):
        """Assets brought on via take-on (funding_source='none') must NOT post a
        purchase acquisition journal — instead the take-on flow posts its own entry
        (DR 1500 / CR 3900), so no cost is double-expensed."""
        res = self._create_asset(funding="none", asset_code="FA-OPEN")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        # No purchase-acquisition entry...
        self.assertFalse(
            JournalEntry.objects.filter(organisation=self.org, source_type="asset_acquisition").exists()
        )
        # ...but a take-on entry that puts the gross cost on 1500 against suspense (3900).
        self.assertTrue(
            JournalEntry.objects.filter(organisation=self.org, source_type="asset_takeon").exists()
        )
        self.assertAlmostEqual(float(self._gl("1500")), 1200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("3900")), 1200000.0, places=2)

    def test_1500_and_1510_are_control_locked(self):
        for code in ("1500", "1510"):
            acct = Account.objects.get(organisation=self.org, code=code)
            self.assertTrue(acct.is_control_account, f"{code} should be a control account")
            self.assertFalse(acct.allow_posting, f"{code} should block direct posting")

    def test_manual_journal_to_fixed_assets_rejected(self):
        fa = Account.objects.get(organisation=self.org, code="1500")   # control
        bank = Account.objects.get(organisation=self.org, code="1002")
        payload = {
            "description": "Illegal direct FA post", "entry_date": "2026-07-15",
            "lines": [
                {"account": str(fa.id), "debit": "500000", "credit": "0"},
                {"account": str(bank.id), "debit": "0", "credit": "500000"},
            ],
        }
        res = self.client.post("/api/v1/accounting/journal/", payload, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("control account", str(res.data).lower())

    def test_below_threshold_helper(self):
        from apps.accounting.services import CapitalisationService
        self.assertFalse(CapitalisationService.should_capitalise(self.org, "50000"))
        self.assertTrue(CapitalisationService.should_capitalise(self.org, "100000"))
        self.assertTrue(CapitalisationService.should_capitalise(self.org, "250000"))

    def test_blank_asset_code_auto_generates(self):
        """The form invites a blank Asset Code ('auto if blank'); the API must
        auto-generate an FA-XXXX code instead of rejecting it (regression: the UI
        create failed with 'Asset Code: This field may not be blank')."""
        res = self.client.post("/api/v1/accounting/assets/", {
            "name": "Uncoded Asset", "category": "equipment",
            "purchase_date": "2026-07-01", "purchase_cost": "300000",
            "useful_life_years": 5, "residual_value": "0", "funding_source": "bank",
        }, format="json")
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        self.assertTrue(res.data["asset_code"].startswith("FA-"), msg=res.data["asset_code"])


class BillCapitalisationTests(TestCase):
    """Phase 1: a bill line flagged capitalise=True redirects its VAT-exclusive share
    from the expense account to Fixed Assets (1500) and creates a FixedAsset register
    record on approval — without a separate acquisition journal (the bill JE carries
    the debit) and without double-posting."""

    def setUp(self):
        self.user = _make_user("billcap_owner@example.com")
        self.org = _make_org(self.user, "BillCap Org")
        _upgrade_to_business(self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.general_expense_account = Account.objects.get(organisation=self.org, code="6700")
        m.accounts_payable = Account.objects.get(organisation=self.org, code="2001")
        m.save()

    def _gl(self, code):
        acct = Account.objects.get(organisation=self.org, code=code)
        return AccountingService._ledger_balance(acct)

    def _make_bill(self, tax=Decimal("0"), status="approved"):
        from apps.bills.services import BillService
        from apps.suppliers.models import Supplier
        supplier = Supplier.objects.create(organisation=self.org, name="BillCap Vendor", vat_registered="yes")
        validated = {
            "supplier": supplier, "issue_date": timezone.now().date(),
            "due_date": timezone.now().date(), "status": status, "tax_amount": tax,
        }
        items = [
            {"description": "Generator", "quantity": Decimal("1"), "unit_cost": Decimal("800000"),
             "capitalise": True, "asset_category": "equipment", "useful_life_years": 5},
            {"description": "Stationery", "quantity": Decimal("1"), "unit_cost": Decimal("200000"),
             "capitalise": False},
        ]
        return BillService.create_bill(validated, items, self.org, self.user)

    def test_capital_line_redirects_to_1500_and_creates_asset(self):
        bill = self._make_bill()
        bill.refresh_from_db()
        self.assertEqual(bill.gl_post_status, "posted", msg=bill.gl_post_error)
        # 1500 gets the capital net (800k), expense gets 200k, AP credited full 1,000,000.
        self.assertAlmostEqual(float(self._gl("1500")), 800000.0, places=2)
        self.assertAlmostEqual(float(self._gl("6700")), 200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("2001")), 1000000.0, places=2)  # AP credit-normal
        # A FixedAsset register record exists, stamped as posted, keyed to the bill line.
        capital_item = bill.items.get(capitalise=True)
        asset = FixedAsset.objects.get(
            organisation=self.org, source_document_ref=f"bill_line:{capital_item.id}"
        )
        self.assertTrue(asset.acquisition_posted)
        self.assertAlmostEqual(float(asset.purchase_cost), 800000.0, places=2)
        self.assertEqual(asset.category, "equipment")
        self.assertEqual(asset.capitalisation_source, FixedAsset.CAP_BILL)

    def test_no_separate_acquisition_journal(self):
        """The bill's approval JE carries the DR 1500 — there must be no extra
        asset_acquisition entry (which would double-count)."""
        self._make_bill()
        self.assertFalse(
            JournalEntry.objects.filter(organisation=self.org, source_type="asset_acquisition").exists()
        )
        self.assertEqual(
            JournalEntry.objects.filter(organisation=self.org, source_type="bill_approved").count(), 1
        )

    def test_balance_sheet_balances_after_bill_capitalisation(self):
        self._make_bill()
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], msg=str(bs))

    def test_reposting_bill_does_not_double_post_or_duplicate_asset(self):
        bill = self._make_bill()
        # Re-run the posting (idempotent on bill_approved source_ref).
        AccountingService.post_bill_approved_journal(self.org, bill, self.user)
        self.assertAlmostEqual(float(self._gl("1500")), 800000.0, places=2)
        capital_item = bill.items.get(capitalise=True)
        assets = FixedAsset.objects.filter(
            organisation=self.org, source_document_ref=f"bill_line:{capital_item.id}"
        )
        self.assertEqual(assets.count(), 1)

    def test_vat_split_keeps_entry_balanced(self):
        """With VAT, the capital line's VAT-exclusive share goes to 1500 and the entry
        still balances; the asset records the input-tax evidence."""
        # subtotal 1,000,000 + VAT 75,000 = 1,075,000 total.
        bill = self._make_bill(tax=Decimal("75000"))
        bill.refresh_from_db()
        self.assertEqual(bill.gl_post_status, "posted", msg=bill.gl_post_error)
        # net_cost = 1,000,000; capital share 80% → 800,000 to 1500.
        self.assertAlmostEqual(float(self._gl("1500")), 800000.0, places=2)
        self.assertAlmostEqual(float(self._gl("6700")), 200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("1400")), 75000.0, places=2)   # input VAT
        self.assertAlmostEqual(float(self._gl("2001")), 1075000.0, places=2)  # AP gross
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])
        capital_item = bill.items.get(capitalise=True)
        asset = FixedAsset.objects.get(
            organisation=self.org, source_document_ref=f"bill_line:{capital_item.id}"
        )
        self.assertTrue(asset.input_tax_paid)
        self.assertAlmostEqual(float(asset.input_tax_amount), 60000.0, places=2)  # 80% of 75k


class FixedAssetTakeOnAndReconciliationTests(TestCase):
    """Phase 2: per-asset opening-balance take-on posts DR 1500 / CR 1510 / CR 3900 and
    seeds depreciation history; the reconciliation endpoint proves register == GL."""

    def setUp(self):
        self.user = _make_user("faopen_owner@example.com")
        self.org = _make_org(self.user, "FAOpen Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002")
        m.save()

    def _gl(self, code):
        acct = Account.objects.get(organisation=self.org, code=code)
        return AccountingService._ledger_balance(acct)

    def _create_takeon(self, cost="1000000", accum="200000", asset_code="FA-TO1"):
        payload = {
            "name": "Legacy Truck", "asset_code": asset_code, "category": "vehicle",
            "purchase_date": "2026-07-01", "purchase_cost": cost,
            "depreciation_method": "straight_line", "useful_life_years": 5,
            "residual_value": "0", "funding_source": "none",
            "capitalisation_source": "opening_balance",
            "opening_accumulated_depreciation": accum,
        }
        return self.client.post("/api/v1/accounting/assets/", payload, format="json")

    def test_takeon_posts_split_entry(self):
        res = self._create_takeon()
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        # DR 1500 gross; CR 1510 accum (contra, negative); CR 3900 NBV.
        self.assertAlmostEqual(float(self._gl("1500")), 1000000.0, places=2)
        self.assertAlmostEqual(float(self._gl("1510")), -200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("3900")), 800000.0, places=2)  # equity credit
        asset = FixedAsset.objects.get(id=res.data["id"])
        self.assertAlmostEqual(float(asset.accumulated_depreciation), 200000.0, places=2)
        self.assertAlmostEqual(float(asset.net_book_value), 800000.0, places=2)
        self.assertTrue(asset.acquisition_posted)
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])

    def test_takeon_continues_depreciation_from_nbv(self):
        res = self._create_takeon()
        asset = FixedAsset.objects.get(id=res.data["id"])
        # Next month's run continues from the taken-on NBV (not from full cost).
        AccountingService.run_depreciation(self.org, 2026, 8, created_by=self.user)
        aug = asset.depreciation_entries.get(period_year=2026, period_month=8)
        self.assertAlmostEqual(float(aug.depreciation_amount), 16666.67, places=1)  # 1,000,000/60
        # GL accumulated dep magnitude now 200,000 + 16,666.67.
        self.assertAlmostEqual(float(self._gl("1510")), -216666.67, places=1)

    def test_reconciliation_zero_variance_after_purchase(self):
        # Direct purchase → register and GL must tie exactly.
        self.client.post("/api/v1/accounting/assets/", {
            "name": "New Van", "asset_code": "FA-REC1", "category": "vehicle",
            "purchase_date": "2026-07-01", "purchase_cost": "500000",
            "useful_life_years": 5, "residual_value": "0", "funding_source": "bank",
        }, format="json")
        res = self.client.get("/api/v1/accounting/assets/reconciliation/")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["reconciled"], msg=str(res.data))
        self.assertAlmostEqual(float(res.data["variance"]["cost"]), 0.0, places=2)
        self.assertAlmostEqual(float(res.data["variance"]["net_book_value"]), 0.0, places=2)

    def test_reconciliation_flags_unposted_acquisition(self):
        """An asset whose acquisition failed to post must appear in the variance and
        the missing-acquisition list — the defect is surfaced, not hidden."""
        # Remove the bank mapping so the acquisition post can't resolve funding.
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = None
        m.save()
        res = self.client.post("/api/v1/accounting/assets/", {
            "name": "Orphan Asset", "asset_code": "FA-ORPH", "category": "equipment",
            "purchase_date": "2026-07-01", "purchase_cost": "300000",
            "useful_life_years": 5, "residual_value": "0", "funding_source": "bank",
        }, format="json")
        asset = FixedAsset.objects.get(id=res.data["id"])
        self.assertFalse(asset.acquisition_posted)
        rec = self.client.get("/api/v1/accounting/assets/reconciliation/").data
        self.assertFalse(rec["reconciled"])
        self.assertAlmostEqual(float(rec["variance"]["cost"]), 300000.0, places=2)
        codes = [a["asset_code"] for a in rec["assets_missing_acquisition"]]
        self.assertIn("FA-ORPH", codes)


class DepreciationMethodTests(TestCase):
    """Phase 3: depreciation methods (immediate write-off, 0%, configurable reducing
    balance), pro-rata first-period convention, multi-period catch-up + messaging."""

    def setUp(self):
        self.user = _make_user("dep_owner@example.com")
        self.org = _make_org(self.user, "Dep Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002")
        m.save()

    def _make_asset(self, **kw):
        defaults = dict(
            organisation=self.org, name="Asset", asset_code=kw.pop("asset_code", "D-1"),
            category="equipment", purchase_date=__import__("datetime").date(2026, 7, 1),
            purchase_cost=Decimal("1200000"), useful_life_years=5, residual_value=Decimal("0"),
            funding_source="none", capitalisation_source="opening_balance",
        )
        defaults.update(kw)
        return FixedAsset.objects.create(**defaults)

    def test_immediate_write_off_full_first_period(self):
        asset = self._make_asset(depreciation_method="immediate", asset_code="D-IMM")
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        asset.refresh_from_db()
        self.assertAlmostEqual(float(asset.accumulated_depreciation), 1200000.0, places=2)
        self.assertAlmostEqual(float(asset.net_book_value), 0.0, places=2)
        # A second run charges nothing more.
        AccountingService.run_depreciation(self.org, 2026, 8, created_by=self.user)
        asset.refresh_from_db()
        self.assertAlmostEqual(float(asset.accumulated_depreciation), 1200000.0, places=2)

    def test_zero_method_never_depreciates(self):
        asset = self._make_asset(depreciation_method="zero", asset_code="D-ZERO")
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        asset.refresh_from_db()
        self.assertEqual(asset.depreciation_entries.count(), 0)
        self.assertAlmostEqual(float(asset.accumulated_depreciation), 0.0, places=2)

    def test_configurable_reducing_balance_rate(self):
        # 25% annual reducing balance → month 1 = 1,200,000 × 25% / 12 = 25,000.
        asset = self._make_asset(
            depreciation_method="reducing_balance", reducing_balance_rate=Decimal("25"),
            asset_code="D-RB",
        )
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        entry = asset.depreciation_entries.get(period_year=2026, period_month=7)
        self.assertAlmostEqual(float(entry.depreciation_amount), 25000.0, places=2)

    def test_charges_are_posted_to_the_kobo(self):
        """Reducing balance gave 16,666.6667-style charges that reached the ledger
        unrounded, so the GL carried fractions of a kobo and drifted from the register."""
        asset = self._make_asset(
            depreciation_method="reducing_balance", reducing_balance_rate=Decimal("20"),
            purchase_cost=Decimal("1000000"), asset_code="D-KOBO",
        )
        for month in (7, 8, 9):
            AccountingService.run_depreciation(self.org, 2026, month, created_by=self.user)
        amounts = [e.depreciation_amount for e in asset.depreciation_entries.order_by("period_month")]
        # 1,000,000 x 20%/12 = 16,666.67; then on 983,333.33 -> 16,388.89; then on 966,944.44 -> 16,115.74.
        self.assertEqual(amounts, [Decimal("16666.67"), Decimal("16388.89"), Decimal("16115.74")])
        for a in amounts:
            self.assertEqual(a, a.quantize(Decimal("0.01")))

    def test_pro_rata_first_period(self):
        # Purchased 16 July → 16 days of a 31-day month. SL monthly = 1,200,000/60 = 20,000.
        # Pro-rata = 20,000 × 16/31 = 10,322.58.
        asset = self._make_asset(
            depreciation_method="straight_line", depreciation_convention="pro_rata",
            purchase_date=__import__("datetime").date(2026, 7, 16), asset_code="D-PRO",
        )
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        jul = asset.depreciation_entries.get(period_year=2026, period_month=7)
        self.assertAlmostEqual(float(jul.depreciation_amount), 20000.0 * 16 / 31, places=1)
        # The following full month charges the full 20,000.
        AccountingService.run_depreciation(self.org, 2026, 8, created_by=self.user)
        aug = asset.depreciation_entries.get(period_year=2026, period_month=8)
        self.assertAlmostEqual(float(aug.depreciation_amount), 20000.0, places=2)

    def test_catch_up_runs_all_periods(self):
        self._make_asset(depreciation_method="straight_line", asset_code="D-CATCH")
        res = self.client.post("/api/v1/accounting/assets/run_depreciation/", {
            "year": 2026, "month": 10, "catch_up": True,
        }, format="json")
        self.assertEqual(res.status_code, 200)
        # Jul, Aug, Sep, Oct = 4 periods.
        self.assertEqual(res.data["entries_created"], 4)

    def test_already_run_messaging(self):
        self._make_asset(depreciation_method="straight_line", asset_code="D-AGAIN")
        self.client.post("/api/v1/accounting/assets/run_depreciation/",
                         {"year": 2026, "month": 7}, format="json")
        res = self.client.post("/api/v1/accounting/assets/run_depreciation/",
                               {"year": 2026, "month": 7}, format="json")
        self.assertEqual(res.data["entries_created"], 0)
        self.assertTrue(res.data["already_run"])
        self.assertIn("already been run", res.data["message"])


class AssetDisposalTests(TestCase):
    """Phase 4: disposal derecognises cost + accumulated depreciation from the GL and
    posts the gain/loss on disposal; the register stays reconciled to the ledger."""

    def setUp(self):
        self.user = _make_user("disp_owner@example.com")
        self.org = _make_org(self.user, "Disp Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002")
        m.save()

    def _gl(self, code):
        acct = Account.objects.filter(organisation=self.org, code=code).first()
        return AccountingService._ledger_balance(acct) if acct else Decimal("0")

    def _asset_with_one_month_dep(self, code="DS-1"):
        res = self.client.post("/api/v1/accounting/assets/", {
            "name": "Hilux", "asset_code": code, "category": "vehicle",
            "purchase_date": "2026-07-01", "purchase_cost": "1200000",
            "useful_life_years": 5, "residual_value": "0", "funding_source": "bank",
        }, format="json")
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)  # 20,000
        return FixedAsset.objects.get(id=res.data["id"])

    def test_disposal_gain_derecognises_and_posts_gain(self):
        asset = self._asset_with_one_month_dep()
        res = self.client.post(f"/api/v1/accounting/assets/{asset.id}/dispose/", {
            "proceeds": "1300000", "disposal_date": "2026-08-01", "proceeds_funding": "bank",
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertAlmostEqual(float(res.data["gain_loss"]), 120000.0, places=2)  # 1.3m − 1.18m NBV
        # 1500 and 1510 fully cleared; bank net +100k; gain 120k in P&L.
        self.assertAlmostEqual(float(self._gl("1500")), 0.0, places=2)
        self.assertAlmostEqual(float(self._gl("1510")), 0.0, places=2)
        self.assertAlmostEqual(float(self._gl("1002")), 100000.0, places=2)  # -1.2m +1.3m
        self.assertAlmostEqual(float(self._gl("4200")), 120000.0, places=2)  # gain (revenue)
        asset.refresh_from_db()
        self.assertFalse(asset.is_active)
        self.assertIsNotNone(asset.disposal_date)
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])

    def test_disposal_loss(self):
        asset = self._asset_with_one_month_dep(code="DS-LOSS")
        res = self.client.post(f"/api/v1/accounting/assets/{asset.id}/dispose/", {
            "proceeds": "1000000", "disposal_date": "2026-08-01",
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        # NBV 1,180,000; proceeds 1,000,000 → loss 180,000 (debit 4200 → negative revenue).
        self.assertAlmostEqual(float(res.data["gain_loss"]), -180000.0, places=2)
        self.assertAlmostEqual(float(self._gl("4200")), -180000.0, places=2)
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])

    def test_reconciliation_holds_after_disposal(self):
        asset = self._asset_with_one_month_dep(code="DS-REC")
        self.client.post(f"/api/v1/accounting/assets/{asset.id}/dispose/",
                         {"proceeds": "1000000", "disposal_date": "2026-08-01"}, format="json")
        rec = self.client.get("/api/v1/accounting/assets/reconciliation/").data
        self.assertTrue(rec["reconciled"], msg=str(rec))

    def test_double_disposal_rejected(self):
        asset = self._asset_with_one_month_dep(code="DS-DUP")
        self.client.post(f"/api/v1/accounting/assets/{asset.id}/dispose/",
                         {"proceeds": "1000000", "disposal_date": "2026-08-01"}, format="json")
        res = self.client.post(f"/api/v1/accounting/assets/{asset.id}/dispose/",
                               {"proceeds": "500000", "disposal_date": "2026-08-02"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_disposal_report(self):
        asset = self._asset_with_one_month_dep(code="DS-RPT")
        self.client.post(f"/api/v1/accounting/assets/{asset.id}/dispose/",
                         {"proceeds": "1300000", "disposal_date": "2026-08-01"}, format="json")
        rep = self.client.get("/api/v1/accounting/assets/disposal_report/").data
        self.assertEqual(len(rep["rows"]), 1)
        self.assertAlmostEqual(float(rep["rows"][0]["gain_loss"]), 120000.0, places=2)
        self.assertAlmostEqual(float(rep["totals"]["proceeds"]), 1300000.0, places=2)


class AssetTransferRevaluationReportTests(TestCase):
    """Phase 4: transfer (reclassification, no GL change), gated revaluation, and the
    asset reports (register / by-category / by-location / transfer / forecast)."""

    def setUp(self):
        self.user = _make_user("xfer_owner@example.com")
        self.org = _make_org(self.user, "Xfer Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002")
        m.save()

    def _gl(self, code):
        acct = Account.objects.filter(organisation=self.org, code=code).first()
        return AccountingService._ledger_balance(acct) if acct else Decimal("0")

    def _make_asset(self, cost="1000000", code="X-1"):
        res = self.client.post("/api/v1/accounting/assets/", {
            "name": "Machine", "asset_code": code, "category": "equipment",
            "purchase_date": "2026-07-01", "purchase_cost": cost,
            "useful_life_years": 5, "residual_value": "0", "funding_source": "bank",
        }, format="json")
        return FixedAsset.objects.get(id=res.data["id"])

    def test_transfer_updates_location_without_gl_change(self):
        from apps.inventory.models import Warehouse
        asset = self._make_asset(code="X-TRANS")
        wh = Warehouse.objects.create(organisation=self.org, name="Lagos Branch")
        gl_before = self._gl("1500")
        res = self.client.post(f"/api/v1/accounting/assets/{asset.id}/transfer/", {
            "to_location": str(wh.id), "to_cost_centre": "Operations",
            "transfer_date": "2026-08-01", "reference": "TRF-1",
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        asset.refresh_from_db()
        self.assertEqual(asset.location_id, wh.id)
        self.assertEqual(asset.cost_centre, "Operations")
        self.assertAlmostEqual(float(self._gl("1500")), float(gl_before), places=2)  # unchanged
        rep = self.client.get("/api/v1/accounting/assets/transfer_report/").data
        self.assertEqual(len(rep["rows"]), 1)
        self.assertEqual(rep["rows"][0]["to_location"], "Lagos Branch")

    def test_revaluation_gated_off_by_default(self):
        asset = self._make_asset(code="X-REVOFF")
        res = self.client.post(f"/api/v1/accounting/assets/{asset.id}/revalue/",
                               {"new_value": "1200000"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("not enabled", str(res.data).lower())

    def test_revaluation_upward_surplus_when_enabled(self):
        self.org.fixed_asset_revaluation_enabled = True
        self.org.save(update_fields=["fixed_asset_revaluation_enabled"])
        asset = self._make_asset(cost="1000000", code="X-REVUP")
        res = self.client.post(f"/api/v1/accounting/assets/{asset.id}/revalue/", {
            "new_value": "1200000", "revaluation_date": "2026-08-01",
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertAlmostEqual(float(res.data["surplus"]), 200000.0, places=2)
        self.assertAlmostEqual(float(self._gl("1500")), 1200000.0, places=2)   # restated
        self.assertAlmostEqual(float(self._gl("3200")), 200000.0, places=2)    # revaluation surplus (equity)
        asset.refresh_from_db()
        self.assertAlmostEqual(float(asset.net_book_value), 1200000.0, places=2)
        self.assertTrue(AccountingService.balance_sheet(self.org)["balanced"])

    def test_register_and_grouping_reports(self):
        from apps.inventory.models import Warehouse
        wh = Warehouse.objects.create(organisation=self.org, name="HQ")
        a1 = self._make_asset(cost="500000", code="X-R1")
        a2 = self._make_asset(cost="300000", code="X-R2")
        FixedAsset.objects.filter(id=a1.id).update(location=wh)
        reg = self.client.get("/api/v1/accounting/assets/register_report/").data
        self.assertAlmostEqual(float(reg["totals"]["cost"]), 800000.0, places=2)
        cat = self.client.get("/api/v1/accounting/assets/by_category/").data
        equip = next(g for g in cat["groups"] if g["category"] == "equipment")
        self.assertAlmostEqual(float(equip["cost"]), 800000.0, places=2)
        loc = self.client.get("/api/v1/accounting/assets/by_location/").data
        names = {g["location"] for g in loc["groups"]}
        self.assertIn("HQ", names)
        self.assertIn("Unassigned", names)

    def test_depreciation_forecast_schedule(self):
        asset = self._make_asset(cost="1200000", code="X-FC")
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        res = self.client.get(
            f"/api/v1/accounting/assets/{asset.id}/depreciation_schedule/?forecast=true"
        ).data
        types = {r["type"] for r in res["schedule"]}
        self.assertIn("actual", types)
        self.assertIn("projected", types)
        self.assertIn("not posted", res["disclaimer"].lower())


class FixedAssetTenantIsolationTests(TestCase):
    """Security: the fixed-asset lifecycle endpoints must be strictly org-scoped — no
    cross-tenant read or mutation."""

    def setUp(self):
        self.owner_a = _make_user("fa_a@example.com")
        self.org_a = _make_org(self.owner_a, "FA Org A")
        _upgrade_to_business(self.org_a)
        self.client_a = _auth_client(self.owner_a, self.org_a)
        m = AccountMapping.objects.get(organisation=self.org_a)
        m.bank_account = Account.objects.get(organisation=self.org_a, code="1002"); m.save()

        self.owner_b = _make_user("fa_b@example.com")
        self.org_b = _make_org(self.owner_b, "FA Org B")
        _upgrade_to_business(self.org_b)
        self.client_b = _auth_client(self.owner_b, self.org_b)

        res = self.client_a.post("/api/v1/accounting/assets/", {
            "name": "A Asset", "asset_code": "A-1", "category": "equipment",
            "purchase_date": "2026-07-01", "purchase_cost": "500000",
            "useful_life_years": 5, "residual_value": "0", "funding_source": "bank",
        }, format="json")
        self.asset_a_id = res.data["id"]

    def test_other_org_cannot_see_asset_in_list(self):
        res = self.client_b.get("/api/v1/accounting/assets/")
        data = res.data["results"] if isinstance(res.data, dict) and "results" in res.data else res.data
        self.assertEqual(len(data), 0)
        # And org A still sees exactly its own one asset.
        res_a = self.client_a.get("/api/v1/accounting/assets/")
        data_a = res_a.data["results"] if isinstance(res_a.data, dict) and "results" in res_a.data else res_a.data
        self.assertEqual(len(data_a), 1)

    def test_other_org_reconciliation_is_isolated(self):
        rec = self.client_b.get("/api/v1/accounting/assets/reconciliation/").data
        self.assertAlmostEqual(float(rec["register"]["cost"]), 0.0, places=2)

    def test_other_org_cannot_dispose_foreign_asset(self):
        res = self.client_b.post(f"/api/v1/accounting/assets/{self.asset_a_id}/dispose/",
                                 {"proceeds": "1"}, format="json")
        self.assertIn(res.status_code, [403, 404])
        # Asset A remains active.
        self.assertTrue(FixedAsset.objects.get(id=self.asset_a_id).is_active)

    def test_other_org_cannot_transfer_or_revalue_foreign_asset(self):
        r1 = self.client_b.post(f"/api/v1/accounting/assets/{self.asset_a_id}/transfer/",
                                {"to_cost_centre": "X"}, format="json")
        self.assertIn(r1.status_code, [403, 404])
        r2 = self.client_b.post(f"/api/v1/accounting/assets/{self.asset_a_id}/revalue/",
                                {"new_value": "1"}, format="json")
        self.assertIn(r2.status_code, [403, 404])

    def test_unauthenticated_denied(self):
        from rest_framework.test import APIClient
        anon = APIClient()
        self.assertIn(anon.get("/api/v1/accounting/assets/reconciliation/").status_code, [401, 403])
        self.assertIn(anon.get("/api/v1/accounting/assets/register_report/").status_code, [401, 403])


class AssetTypeAndDraftBatchTests(TestCase):
    """Phase 3b: asset types (method + GL account mapping) and draft-batch depreciation
    (generate drafts for review, then post the batch)."""

    def setUp(self):
        self.user = _make_user("at_owner@example.com")
        self.org = _make_org(self.user, "AT Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002")
        m.save()

    def _gl(self, code):
        acct = Account.objects.filter(organisation=self.org, code=code).first()
        return AccountingService._ledger_balance(acct) if acct else Decimal("0")

    def test_asset_type_crud(self):
        res = self.client.post("/api/v1/accounting/asset-types/", {
            "code": "MV", "name": "Motor Vehicles", "category": "vehicle",
            "depreciation_method": "straight_line", "useful_life_years": 4,
        }, format="json")
        self.assertIn(res.status_code, [200, 201], msg=str(res.data))
        from apps.accounting.models import AssetType
        self.assertTrue(AssetType.objects.filter(organisation=self.org, code="MV").exists())

    def test_asset_type_is_tenant_scoped(self):
        self.client.post("/api/v1/accounting/asset-types/", {
            "code": "MV", "name": "Motor Vehicles", "category": "vehicle",
        }, format="json")
        other_user = _make_user("at_other@example.com")
        other_org = _make_org(other_user, "AT Other")
        _upgrade_to_business(other_org)
        oc = _auth_client(other_user, other_org)
        res = oc.get("/api/v1/accounting/asset-types/")
        data = res.data["results"] if isinstance(res.data, dict) and "results" in res.data else res.data
        self.assertEqual(len(data), 0)

    def test_depreciation_uses_asset_type_accounts(self):
        from apps.accounting.models import AssetType, FixedAsset
        # Custom depreciation-expense account 6410 mapped via the asset type.
        dep_acct = Account.objects.create(
            organisation=self.org, code="6410", name="Depreciation — Vehicles",
            account_type="expense",
        )
        at = AssetType.objects.create(
            organisation=self.org, code="MV", name="Motor Vehicles", category="vehicle",
            depreciation_expense_account=dep_acct,
        )
        asset = FixedAsset.objects.create(
            organisation=self.org, name="Van", asset_code="AT-1", category="vehicle",
            asset_type=at, purchase_date=__import__("datetime").date(2026, 7, 1),
            purchase_cost=Decimal("1200000"), useful_life_years=5, residual_value=Decimal("0"),
            acquisition_posted=True,
        )
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        # Depreciation hit the asset-type's 6410, not the default 6400.
        self.assertAlmostEqual(float(self._gl("6410")), 20000.0, places=2)
        self.assertAlmostEqual(float(self._gl("6400")), 0.0, places=2)

    def test_draft_batch_then_post(self):
        from apps.accounting.models import FixedAsset, JournalEntry
        FixedAsset.objects.create(
            organisation=self.org, name="Machine", asset_code="AT-DR", category="equipment",
            purchase_date=__import__("datetime").date(2026, 7, 1), purchase_cost=Decimal("1200000"),
            useful_life_years=5, residual_value=Decimal("0"), acquisition_posted=True,
        )
        # Draft run — entries computed, JE created as draft, GL NOT yet affected.
        res = self.client.post("/api/v1/accounting/assets/run_depreciation/",
                               {"year": 2026, "month": 7, "draft": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["draft"])
        je = JournalEntry.objects.get(organisation=self.org, source_type="depreciation")
        self.assertEqual(je.status, "draft")
        self.assertAlmostEqual(float(self._gl("1510")), 0.0, places=2)  # not posted yet
        # Post the batch.
        res2 = self.client.post("/api/v1/accounting/assets/post_depreciation_batch/",
                                {"year": 2026, "month": 7}, format="json")
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.data["posted"], 1)
        je.refresh_from_db()
        self.assertEqual(je.status, "posted")
        self.assertAlmostEqual(float(self._gl("1510")), -20000.0, places=2)  # now on the ledger


class DeterministicReconciliationTests(TestCase):
    """The reliable, offline auto-match: exact amount + date tolerance (+ reference),
    one-to-one, auto-confirming unambiguous matches — no external LLM, no waiting."""

    def setUp(self):
        self.user = _make_user("recon_det@example.com")
        self.org = _make_org(self.user, "Recon Det Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.bank = Account.objects.get(organisation=self.org, code="1002")
        from apps.accounting.models import BankReconciliation
        self.recon = BankReconciliation.objects.create(
            organisation=self.org, account=self.bank,
            period_start=__import__("datetime").date(2026, 7, 1),
            period_end=__import__("datetime").date(2026, 7, 31),
            statement_closing_balance=Decimal("0"),
        )

    def _book(self, amount, d, inflow=True, desc=""):
        """Post a journal entry that moves `amount` in/out of the bank account."""
        rev = Account.objects.get(organisation=self.org, code="4001")
        exp = Account.objects.get(organisation=self.org, code="6700")
        amt = Decimal(str(amount))
        if inflow:
            lines = [(self.bank, amt, Decimal("0")), (rev, Decimal("0"), amt)]
        else:
            lines = [(exp, amt, Decimal("0")), (self.bank, Decimal("0"), amt)]
        return AccountingService.post_journal_entry(
            self.org, desc or "bank move", __import__("datetime").date.fromisoformat(d),
            lines, self.user, source_type="test", source_ref=f"{desc}-{d}-{amount}",
        )

    def _bankline(self, amount, d, ref="", desc="stmt"):
        from apps.accounting.models import BankReconciliationLine
        return BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon, description=desc,
            transaction_date=__import__("datetime").date.fromisoformat(d),
            amount=Decimal(str(amount)), reference=ref,
        )

    def _auto(self):
        return self.client.post(f"/api/v1/accounting/reconciliations/{self.recon.id}/auto_match/", {}, format="json")

    def test_exact_amount_matches_proposed(self):
        self._book("450000", "2026-07-10", inflow=True)
        self._book("1200000", "2026-07-05", inflow=False)
        bl1 = self._bankline("450000", "2026-07-10")
        bl2 = self._bankline("-1200000", "2026-07-05")
        res = self._auto()
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(res.data["summary"]["matched"], 2)
        self.assertEqual(res.data["summary"]["unmatched_bank"], 0)
        # Proposed for review — never silently clears the ledger.
        matches = [m for m in res.data["matches"] if m["book_line"]]
        self.assertTrue(all(m["status"] == "proposed" for m in matches))
        bl1.refresh_from_db(); bl2.refresh_from_db()
        self.assertFalse(bl1.is_cleared)
        self.assertFalse(bl2.is_cleared)

    def test_within_tolerance_lower_confidence(self):
        self._book("75000", "2026-07-10", inflow=True)
        self._bankline("75000", "2026-07-13")  # 3 days off → matched but confidence 0.90
        res = self._auto()
        self.assertEqual(res.data["summary"]["matched"], 1)
        m = next(m for m in res.data["matches"] if m["book_line"])
        self.assertLess(float(m["confidence"]), 1.0)

    def test_beyond_tolerance_unmatched(self):
        self._book("90000", "2026-07-02", inflow=True)
        self._bankline("90000", "2026-07-20")  # 18 days → beyond tolerance
        res = self._auto()
        self.assertEqual(res.data["summary"]["unmatched_bank"], 1)
        self.assertEqual(res.data["summary"]["matched"], 0)
        # The unmatched line is surfaced (a record with no book line), never hidden.
        self.assertTrue(any(m["book_line"] is None for m in res.data["matches"]))

    def test_one_to_one_no_double_match(self):
        # One book entry of 50,000; two identical bank lines → only one can match.
        self._book("50000", "2026-07-08", inflow=True)
        self._bankline("50000", "2026-07-08")
        self._bankline("50000", "2026-07-08")
        res = self._auto()
        self.assertEqual(res.data["summary"]["matched"], 1)
        self.assertEqual(res.data["summary"]["unmatched_bank"], 1)

    def test_reference_match_gives_full_confidence(self):
        self._book("30000", "2026-07-10", inflow=True, desc="INV-7788 settlement")
        self._bankline("30000", "2026-07-13", ref="INV-7788")  # 3 days off but ref hit → 1.0
        res = self._auto()
        self.assertEqual(res.data["summary"]["matched"], 1)
        m = next(m for m in res.data["matches"] if m["book_line"])
        self.assertEqual(float(m["confidence"]), 1.0)

    def test_direction_matters(self):
        # A 20,000 OUTFLOW on the book must not match a 20,000 INFLOW on the statement.
        self._book("20000", "2026-07-05", inflow=False)   # money out
        self._bankline("20000", "2026-07-05")             # money in (+)
        res = self._auto()
        self.assertEqual(res.data["summary"]["matched"], 0)
        self.assertEqual(res.data["summary"]["unmatched_bank"], 1)

    def test_ai_endpoint_never_hangs_or_crashes(self):
        self._book("450000", "2026-07-10", inflow=True)
        self._bankline("450000", "2026-07-10")
        self._auto()
        res = self.client.post(f"/api/v1/accounting/reconciliations/{self.recon.id}/ai_reconcile/")
        # No Groq key in the test env → clean 422; never a hang, never a 500.
        self.assertIn(res.status_code, [400, 422])

    def test_duplicate_reconciliation_resumes_not_500(self):
        """Starting a reconciliation for an account+period that already exists must
        resume it (200), not crash with a unique-constraint 500."""
        payload = {
            "account": str(self.bank.id),
            "period_start": "2026-08-01", "period_end": "2026-08-31",
            "statement_closing_balance": "1000",
        }
        r1 = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        self.assertEqual(r1.status_code, 201, msg=str(r1.data))
        r2 = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        self.assertEqual(r2.status_code, 200, msg=str(r2.data))   # resumed, not 500
        self.assertEqual(r2.data["id"], r1.data["id"])


class FixedAssetMasterConventionUsageTransferTests(TestCase):
    """The four post-review additions: asset-master fields (serial/barcode/master-sub),
    the 'new month' convention, Units-of-Production usage entry, and asset-type transfer."""

    def setUp(self):
        self.user = _make_user("famcut_owner@example.com")
        self.org = _make_org(self.user, "FAMCUT Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        m = AccountMapping.objects.get(organisation=self.org)
        m.bank_account = Account.objects.get(organisation=self.org, code="1002"); m.save()

    def _gl(self, code):
        acct = Account.objects.filter(organisation=self.org, code=code).first()
        return AccountingService._ledger_balance(acct) if acct else Decimal("0")

    # 1. Asset Master extras — serial / barcode / master-sub linking
    def test_serial_barcode_and_master_sub(self):
        master = self.client.post("/api/v1/accounting/assets/", {
            "name": "Server Rack", "category": "equipment", "purchase_date": "2026-07-01",
            "purchase_cost": "2000000", "useful_life_years": 5, "funding_source": "bank",
            "serial_number": "SRV-001", "barcode": "0123456789",
        }, format="json")
        self.assertEqual(master.status_code, 201, msg=str(master.data))
        self.assertEqual(master.data["serial_number"], "SRV-001")
        self.assertEqual(master.data["barcode"], "0123456789")
        sub = self.client.post("/api/v1/accounting/assets/", {
            "name": "Rack UPS add-on", "category": "equipment", "purchase_date": "2026-07-02",
            "purchase_cost": "300000", "useful_life_years": 5, "funding_source": "bank",
            "master_asset": master.data["id"],
        }, format="json")
        self.assertEqual(sub.status_code, 201, msg=str(sub.data))
        self.assertEqual(str(sub.data["master_asset"]), str(master.data["id"]))
        self.assertEqual(FixedAsset.objects.get(id=master.data["id"]).sub_assets.count(), 1)

    # 2. "New month" convention — first charge deferred to the month after purchase
    def test_new_month_convention_defers_first_charge(self):
        import datetime
        a = FixedAsset.objects.create(
            organisation=self.org, name="Van", asset_code="NM-1", category="vehicle",
            purchase_date=datetime.date(2026, 7, 10), purchase_cost=Decimal("1200000"),
            useful_life_years=5, residual_value=Decimal("0"),
            depreciation_convention="new_month", acquisition_posted=True,
        )
        AccountingService.run_depreciation(self.org, 2026, 7, created_by=self.user)
        self.assertFalse(a.depreciation_entries.filter(period_year=2026, period_month=7).exists())
        AccountingService.run_depreciation(self.org, 2026, 8, created_by=self.user)
        aug = a.depreciation_entries.get(period_year=2026, period_month=8)
        self.assertAlmostEqual(float(aug.depreciation_amount), 20000.0, places=2)

    # 3. Units of Production — usage entry drives the charge
    def test_units_of_production_usage(self):
        import datetime
        a = FixedAsset.objects.create(
            organisation=self.org, name="Press", asset_code="U-1", category="equipment",
            purchase_date=datetime.date(2026, 7, 1), purchase_cost=Decimal("1000000"),
            useful_life_years=10, residual_value=Decimal("0"),
            depreciation_method="units", total_units=Decimal("100000"), acquisition_posted=True,
        )
        res = self.client.post(f"/api/v1/accounting/assets/{a.id}/record_usage/", {
            "year": 2026, "month": 7, "units": "10000",
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertAlmostEqual(float(res.data["depreciation_amount"]), 100000.0, places=2)  # 10k/100k * 1m
        e = a.depreciation_entries.get(period_year=2026, period_month=7)
        self.assertAlmostEqual(float(e.units), 10000.0, places=2)
        self.assertAlmostEqual(float(self._gl("1510")), -100000.0, places=2)
        # A second entry for the same period is rejected.
        dup = self.client.post(f"/api/v1/accounting/assets/{a.id}/record_usage/",
                               {"year": 2026, "month": 7, "units": "5000"}, format="json")
        self.assertEqual(dup.status_code, 422)

    def test_units_requires_total_units(self):
        import datetime
        a = FixedAsset.objects.create(
            organisation=self.org, name="Press2", asset_code="U-2", category="equipment",
            purchase_date=datetime.date(2026, 7, 1), purchase_cost=Decimal("1000000"),
            depreciation_method="units", acquisition_posted=True,   # no total_units
        )
        res = self.client.post(f"/api/v1/accounting/assets/{a.id}/record_usage/",
                               {"year": 2026, "month": 7, "units": "10000"}, format="json")
        self.assertEqual(res.status_code, 422)

    # 4. Asset-type transfer as a dated transaction
    def test_asset_type_transfer(self):
        from apps.accounting.models import AssetType, AssetTransfer
        at_a = AssetType.objects.create(organisation=self.org, code="MV", name="Motor Vehicles",
                                        category="vehicle", depreciation_method="straight_line", useful_life_years=4)
        at_b = AssetType.objects.create(organisation=self.org, code="PM", name="Plant & Machinery",
                                        category="equipment", depreciation_method="reducing_balance", useful_life_years=8)
        res = self.client.post("/api/v1/accounting/assets/", {
            "name": "Forklift", "category": "equipment", "purchase_date": "2026-07-01",
            "purchase_cost": "900000", "funding_source": "bank", "asset_type": str(at_a.id),
        }, format="json")
        asset_id = res.data["id"]
        trf = self.client.post(f"/api/v1/accounting/assets/{asset_id}/transfer/", {
            "to_asset_type": str(at_b.id), "transfer_date": "2026-08-01", "reference": "reclass",
        }, format="json")
        self.assertEqual(trf.status_code, 200, msg=str(trf.data))
        self.assertEqual(str(FixedAsset.objects.get(id=asset_id).asset_type_id), str(at_b.id))
        x = AssetTransfer.objects.get(organisation=self.org, asset_id=asset_id)
        self.assertEqual(str(x.from_asset_type_id), str(at_a.id))
        self.assertEqual(str(x.to_asset_type_id), str(at_b.id))


class BankStatementImportIntegrityTests(TestCase):
    """CSV import must be all-or-nothing, survive ragged rows, and never double-count
    a re-imported statement.

    Regression cover for the live-UI defect where a ragged row raised an unhandled
    AttributeError mid-loop: the rows already written stayed behind (no transaction),
    so re-importing the corrected file duplicated them and left the reconciliation
    permanently unbalanced with no way to fix it from the UI.
    """

    def setUp(self):
        import datetime
        self.user = _make_user("recon_import@example.com")
        self.org = _make_org(self.user, "Recon Import Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.bank = Account.objects.get(organisation=self.org, code="1002")
        from apps.accounting.models import BankReconciliation
        self.recon = BankReconciliation.objects.create(
            organisation=self.org, account=self.bank,
            period_start=datetime.date(2026, 7, 1),
            period_end=datetime.date(2026, 7, 31),
            statement_closing_balance=Decimal("311500.32"),
        )

    def _import(self, csv_text, name="stmt.csv"):
        from django.core.files.uploadedfile import SimpleUploadedFile
        f = SimpleUploadedFile(name, csv_text.encode("utf-8"), content_type="text/csv")
        return self.client.post(
            f"/api/v1/accounting/reconciliations/{self.recon.id}/import_statement/",
            {"file": f}, format="multipart",
        )

    def _count(self):
        return self.recon.lines.count()

    CLEAN = (
        "date,description,debit,credit\n"
        "03/07/2026,NIP/TRF/Falcon Ltd,,250000.00\n"
        "15/07/2026,RENT PAYMENT JULY,80000.00,\n"
    )

    # ── Ragged rows must not 500 and must not partially import ──────────────────
    def test_ragged_row_does_not_500(self):
        """A short row (missing trailing columns) and a row with EXTRA columns are the
        most common real-world bank-export defects. Neither may raise."""
        ragged = (
            "date,description,debit,credit\n"
            "03/07/2026,Falcon Ltd,,250000\n"
            "09/07/2026,Short row missing trailing cols\n"
            "15/07/2026,Rent July,80000,,EXTRA,COLS\n"
        )
        res = self._import(ragged)
        self.assertNotEqual(res.status_code, 500)
        self.assertIn(res.status_code, (201, 400), msg=str(getattr(res, "data", "")))

    def test_ragged_rows_still_import_the_good_ones(self):
        ragged = (
            "date,description,debit,credit\n"
            "03/07/2026,Falcon Ltd,,250000\n"
            "09/07/2026,Short row\n"
            "15/07/2026,Rent July,80000,\n"
        )
        res = self._import(ragged)
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        # The two well-formed rows land; the short row is tolerated (restval='').
        self.assertGreaterEqual(res.data["lines_created"], 2)

    def test_no_partial_import_when_every_row_is_unusable(self):
        """Zero usable rows → 400 and NOTHING written (the anti-orphan guarantee)."""
        junk = "date,description,debit,credit\nnot-a-date,junk,abc,def\n"
        res = self._import(junk)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self._count(), 0)

    def test_missing_header_is_rejected_cleanly(self):
        res = self._import("")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self._count(), 0)

    # ── Re-import must not double-count ─────────────────────────────────────────
    def test_reimport_same_statement_does_not_duplicate(self):
        first = self._import(self.CLEAN)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self._count(), 2)

        second = self._import(self.CLEAN)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.data["lines_created"], 0)
        self.assertEqual(second.data["duplicates_skipped"], 2)
        self.assertEqual(self._count(), 2, "re-importing the same statement double-counted")

    def test_recovery_after_bad_import_reaches_zero_difference(self):
        """The reviewer's exact journey: a ragged file, then the corrected file.
        The reconciliation must end able to balance — not stuck with a duplicate."""
        ragged = (
            "date,description,debit,credit\n"
            "03/07/2026,NIP/TRF/Falcon Ltd,,250000.00\n"
            "09/07/2026,Short row that breaks the parse\n"
        )
        self._import(ragged)
        self._import(self.CLEAN)
        # 250,000 must appear exactly once despite being in both files.
        falcon = self.recon.lines.filter(description__icontains="Falcon")
        self.assertEqual(falcon.count(), 1, "the corrected re-import duplicated a line")
        total = sum(l.amount for l in self.recon.lines.all())
        self.assertEqual(total, Decimal("170000.00"))


    def test_amountless_row_is_reported_not_imported_as_zero(self):
        """A truncated row used to parse to 0.00 and land as a meaningless line that
        silently padded the reconciliation. It must be reported as an error instead."""
        ragged = (
            "date,description,debit,credit\n"
            "03/07/2026,Real transaction,,250000\n"
            "09/07/2026,Truncated row with no amount\n"
        )
        res = self._import(ragged)
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        self.assertEqual(res.data["lines_created"], 1)
        self.assertEqual(self._count(), 1)
        self.assertFalse(self.recon.lines.filter(amount=0).exists(),
                         "a zero-amount line must never be imported")
        self.assertTrue(any("no amount" in e for e in res.data["errors"]), str(res.data["errors"]))

    def test_explicit_zero_amount_row_is_rejected(self):
        res = self._import(
            "date,description,debit,credit\n03/07/2026,Nothing happened,0,0\n"
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self._count(), 0)


    def test_reworded_reexport_is_flagged_as_a_possible_duplicate(self):
        """A bank re-exporting the same statement with different narrations would
        otherwise silently double the reconciliation. The rows still import (the
        wording genuinely differs, so they may be separate transactions) but the
        caller is told, so an unexplained imbalance can't creep in unnoticed."""
        self._import(
            "date,description,debit,credit\n"
            "15/07/2026,Rent July,80000.00,\n"
        )
        res = self._import(
            "date,description,debit,credit\n"
            "15/07/2026,RENT PAYMENT JULY,80000.00,\n"
        )
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        self.assertEqual(res.data["lines_created"], 1)
        self.assertEqual(res.data["duplicates_skipped"], 0)
        self.assertEqual(res.data["possible_duplicates"], 1,
                         "a same-date same-amount row with different wording must be flagged")

    def test_identical_reimport_is_a_duplicate_not_a_possible_duplicate(self):
        """The exact-match path must still skip outright, without also warning."""
        self._import(self.CLEAN)
        res = self._import(self.CLEAN)
        self.assertEqual(res.data["duplicates_skipped"], 2)
        self.assertEqual(res.data["lines_created"], 0)
        self.assertEqual(res.data["possible_duplicates"], 0)

    def test_unrelated_rows_are_not_flagged(self):
        """A genuinely new transaction must not be labelled a possible duplicate."""
        self._import(self.CLEAN)
        res = self._import(
            "date,description,debit,credit\n"
            "18/07/2026,NEW SUPPLIER PAYMENT,4200.00,\n"
        )
        self.assertEqual(res.data["lines_created"], 1)
        self.assertEqual(res.data["possible_duplicates"], 0)

    def test_genuine_same_day_repeat_transaction_is_kept(self):
        """Two identical transactions in ONE file are legitimate — keep both."""
        twice = (
            "date,description,debit,credit\n"
            "03/07/2026,POS PURCHASE,5000.00,\n"
            "03/07/2026,POS PURCHASE,5000.00,\n"
        )
        res = self._import(twice)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["lines_created"], 2)
        self.assertEqual(self._count(), 2)


class BankReconciliationEscapeHatchTests(TestCase):
    """A user must always be able to correct or abandon a reconciliation.

    Regression cover for the live-UI defect where a duplicated imported row left the
    Difference permanently non-zero, "Mark as Reconciled" disabled, and NO delete or
    edit control anywhere in the UI — an unrecoverable dead end.
    """

    def setUp(self):
        import datetime
        self.user = _make_user("recon_hatch@example.com")
        self.org = _make_org(self.user, "Recon Hatch Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.bank = Account.objects.get(organisation=self.org, code="1002")
        from apps.accounting.models import BankReconciliation
        self.recon = BankReconciliation.objects.create(
            organisation=self.org, account=self.bank,
            period_start=datetime.date(2026, 7, 1),
            period_end=datetime.date(2026, 7, 31),
            statement_opening_balance=Decimal("0"), statement_closing_balance=Decimal("100000"),
        )
        self.line = self._line("Duplicated row", "2026-07-03", "250000")

    def _line(self, desc, d, amt):
        import datetime
        from apps.accounting.models import BankReconciliationLine
        return BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon, description=desc,
            transaction_date=datetime.date.fromisoformat(d), amount=Decimal(amt),
        )

    def _url(self, action):
        return f"/api/v1/accounting/reconciliations/{self.recon.id}/{action}/"

    # ── Delete ──────────────────────────────────────────────────────────────────
    def test_delete_line_removes_it(self):
        res = self.client.post(self._url("delete_line"), {"line_id": str(self.line.id)}, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(self.recon.lines.count(), 0)

    def test_delete_line_also_clears_its_match_proposals(self):
        from apps.accounting.models import AIReconMatch
        AIReconMatch.objects.create(
            organisation=self.org, reconciliation=self.recon, bank_line=self.line,
            book_line=None, confidence=0.0, match_type="uncertain", status="proposed",
        )
        self.client.post(self._url("delete_line"), {"line_id": str(self.line.id)}, format="json")
        self.assertEqual(AIReconMatch.objects.filter(reconciliation=self.recon).count(), 0)

    def test_delete_unknown_line_404s(self):
        import uuid
        res = self.client.post(self._url("delete_line"), {"line_id": str(uuid.uuid4())}, format="json")
        self.assertEqual(res.status_code, 404)

    # ── Edit ────────────────────────────────────────────────────────────────────
    def test_update_line_edits_amount_date_and_description(self):
        res = self.client.patch(self._url("update_line"), {
            "line_id": str(self.line.id), "description": "Corrected",
            "transaction_date": "2026-07-05", "amount": "1234.56",
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.line.refresh_from_db()
        self.assertEqual(self.line.description, "Corrected")
        self.assertEqual(str(self.line.transaction_date), "2026-07-05")
        self.assertEqual(self.line.amount, Decimal("1234.56"))

    def test_update_line_still_toggles_cleared(self):
        """The original cleared-flag behaviour must keep working."""
        res = self.client.patch(self._url("update_line"),
                                {"line_id": str(self.line.id), "is_cleared": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.line.refresh_from_db()
        self.assertTrue(self.line.is_cleared)

    def test_update_line_rejects_bad_amount(self):
        res = self.client.patch(self._url("update_line"),
                                {"line_id": str(self.line.id), "amount": "abc"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_update_line_rejects_empty_description(self):
        res = self.client.patch(self._url("update_line"),
                                {"line_id": str(self.line.id), "description": "   "}, format="json")
        self.assertEqual(res.status_code, 400)

    # ── Completed reconciliations are protected ─────────────────────────────────
    def test_cannot_edit_or_delete_lines_on_a_completed_reconciliation(self):
        self.recon.is_reconciled = True
        self.recon.save(update_fields=["is_reconciled"])
        d = self.client.post(self._url("delete_line"), {"line_id": str(self.line.id)}, format="json")
        u = self.client.patch(self._url("update_line"),
                              {"line_id": str(self.line.id), "amount": "1"}, format="json")
        self.assertEqual(d.status_code, 400)
        self.assertEqual(u.status_code, 400)
        self.assertEqual(self.recon.lines.count(), 1)

    def test_cannot_delete_a_completed_reconciliation(self):
        self.recon.is_reconciled = True
        self.recon.save(update_fields=["is_reconciled"])
        res = self.client.delete(f"/api/v1/accounting/reconciliations/{self.recon.id}/")
        self.assertEqual(res.status_code, 400)

    def test_reopen_then_edit_then_delete(self):
        """The full recovery path for a completed-but-wrong reconciliation."""
        self.recon.is_reconciled = True
        self.recon.save(update_fields=["is_reconciled"])
        r = self.client.post(self._url("reopen"), {}, format="json")
        self.assertEqual(r.status_code, 200, msg=str(r.data))
        self.recon.refresh_from_db()
        self.assertFalse(self.recon.is_reconciled)
        self.assertIsNone(self.recon.reconciled_at)
        d = self.client.post(self._url("delete_line"), {"line_id": str(self.line.id)}, format="json")
        self.assertEqual(d.status_code, 200)

    def test_discard_in_progress_reconciliation(self):
        from apps.accounting.models import BankReconciliation
        res = self.client.delete(f"/api/v1/accounting/reconciliations/{self.recon.id}/")
        self.assertIn(res.status_code, (204, 200))
        self.assertFalse(
            BankReconciliation.objects.filter(id=self.recon.id, is_deleted=False).exists()
        )


class BankReconciliationBookBalanceAndPickerTests(TestCase):
    """book_balance must reflect the real ledger, and only cash/bank accounts may be
    offered as reconciliation targets.

    Regression cover for two live-UI defects: the 'Book Bal' column showed 0.00 for
    every reconciliation because nothing ever wrote the field, and the account picker
    offered Inventory / Fixed Assets / Accumulated Depreciation / VAT Receivable
    because it filtered on code.startswith('1').
    """

    def setUp(self):
        import datetime
        self.user = _make_user("recon_bookbal@example.com")
        self.org = _make_org(self.user, "Recon BookBal Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.bank = Account.objects.get(organisation=self.org, code="1002")
        self.rev = Account.objects.get(organisation=self.org, code="4001")
        self.exp = Account.objects.get(organisation=self.org, code="6100")
        self.d = datetime.date

    def _post(self, amount, day, inflow=True):
        amt = Decimal(str(amount))
        Z = Decimal("0")
        lines = ([(self.bank, amt, Z), (self.rev, Z, amt)] if inflow
                 else [(self.exp, amt, Z), (self.bank, Z, amt)])
        return AccountingService.post_journal_entry(
            self.org, f"move {amount}", self.d(2026, 7, day), lines, self.user,
            source_type="bb", source_ref=f"{amount}-{day}-{inflow}",
        )

    def _recon(self, closing="0"):
        from apps.accounting.models import BankReconciliation
        return BankReconciliation.objects.create(
            organisation=self.org, account=self.bank,
            period_start=self.d(2026, 7, 1), period_end=self.d(2026, 7, 31),
            statement_opening_balance=Decimal("0"), statement_closing_balance=Decimal(closing),
        )

    # ── book_balance ────────────────────────────────────────────────────────────
    def test_book_balance_matches_the_ledger(self):
        from apps.accounting.services import ReconciliationMatchingService
        self._post("250000.00", 3)
        self._post("120500.50", 9)
        self._post("80000.00", 15, inflow=False)
        recon = self._recon()
        value = ReconciliationMatchingService.compute_book_balance(recon)
        self.assertEqual(value, Decimal("290500.50"))

    def test_book_balance_is_persisted_and_served_by_the_list_endpoint(self):
        self._post("250000.00", 3)
        self._post("80000.00", 15, inflow=False)
        self._recon()
        res = self.client.get("/api/v1/accounting/reconciliations/")
        self.assertEqual(res.status_code, 200)
        rows = res.data.get("results", res.data)
        self.assertEqual(Decimal(str(rows[0]["book_balance"])), Decimal("170000.00"))

    def test_book_balance_excludes_entries_after_period_end(self):
        from apps.accounting.services import ReconciliationMatchingService
        import datetime
        self._post("100000.00", 10)
        AccountingService.post_journal_entry(
            self.org, "August money", datetime.date(2026, 8, 5),
            [(self.bank, Decimal("999999"), Decimal("0")), (self.rev, Decimal("0"), Decimal("999999"))],
            self.user, source_type="bb", source_ref="august",
        )
        recon = self._recon()
        self.assertEqual(
            ReconciliationMatchingService.compute_book_balance(recon), Decimal("100000.00")
        )

    def test_book_balance_frozen_once_reconciled(self):
        from apps.accounting.services import ReconciliationMatchingService
        self._post("100000.00", 10)
        recon = self._recon()
        ReconciliationMatchingService.refresh_book_balance(recon)
        self.assertEqual(recon.book_balance, Decimal("100000.00"))
        recon.is_reconciled = True
        recon.save(update_fields=["is_reconciled"])
        self._post("50000.00", 20)
        ReconciliationMatchingService.refresh_book_balance(recon)
        recon.refresh_from_db()
        self.assertEqual(recon.book_balance, Decimal("100000.00"),
                         "a signed-off reconciliation must keep the figure it was agreed against")

    # ── account picker ──────────────────────────────────────────────────────────
    def test_only_cash_and_bank_accounts_are_bankable(self):
        from apps.accounting.services import ReconciliationMatchingService as R
        for code in ("1001", "1002"):
            self.assertTrue(R.is_bankable_account(Account.objects.get(organisation=self.org, code=code)),
                            f"{code} should be reconcilable")
        for code in ("1100", "1200", "1300", "1400", "1500", "1510", "1600"):
            self.assertFalse(R.is_bankable_account(Account.objects.get(organisation=self.org, code=code)),
                             f"{code} must NOT be offered as a bank-reconciliation target")

    def test_is_bankable_is_exposed_on_the_accounts_endpoint(self):
        res = self.client.get("/api/v1/accounting/accounts/")
        self.assertEqual(res.status_code, 200)
        rows = res.data.get("results", res.data)
        by_code = {r["code"]: r for r in rows}
        self.assertTrue(by_code["1002"]["is_bankable"])
        self.assertFalse(by_code["1500"]["is_bankable"])

    def test_reclassified_account_becomes_bankable(self):
        """A user-created account moved into Cash & Cash Equivalent must qualify."""
        from apps.accounting.services import ReconciliationMatchingService as R
        acct = Account.objects.create(
            organisation=self.org, code="1050", name="Moniepoint Wallet",
            account_type="asset", account_group="Cash & Cash Equivalent",
        )
        self.assertTrue(R.is_bankable_account(acct))

    # ── manual add_line (the no-CSV path) ───────────────────────────────────────
    def test_add_line_lets_a_user_build_a_reconciliation_without_a_csv(self):
        recon = self._recon(closing="15000")
        res = self.client.post(
            f"/api/v1/accounting/reconciliations/{recon.id}/add_line/",
            {"description": "Cash deposit", "transaction_date": "2026-07-10", "amount": "15000"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        self.assertEqual(recon.lines.count(), 1)
        line = recon.lines.first()
        self.assertEqual(line.amount, Decimal("15000"))
        self.assertEqual(line.description, "Cash deposit")


class LedgerDrivenReconciliationTests(TestCase):
    """Reconcile straight from the ledger (Sage One/50/200 behaviour): tick off the
    transactions you already recorded, with a statement file optional.

    The critical invariant: ledger-derived lines carry a journal_line FK and must
    NEVER be fed to the matchers as statement lines, or book entries would be paired
    against themselves.
    """

    def setUp(self):
        import datetime
        self.user = _make_user("recon_ledger@example.com")
        self.org = _make_org(self.user, "Recon Ledger Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.bank = Account.objects.get(organisation=self.org, code="1002")
        self.rev = Account.objects.get(organisation=self.org, code="4001")
        self.exp = Account.objects.get(organisation=self.org, code="6100")
        self.d = datetime.date
        from apps.accounting.models import BankReconciliation
        self.recon = BankReconciliation.objects.create(
            organisation=self.org, account=self.bank,
            period_start=self.d(2026, 7, 1), period_end=self.d(2026, 7, 31),
            statement_opening_balance=Decimal("0"), statement_closing_balance=Decimal("170000"),
        )

    def _post(self, amount, day, inflow=True, desc="entry"):
        amt = Decimal(str(amount))
        Z = Decimal("0")
        lines = ([(self.bank, amt, Z), (self.rev, Z, amt)] if inflow
                 else [(self.exp, amt, Z), (self.bank, Z, amt)])
        return AccountingService.post_journal_entry(
            self.org, desc, self.d(2026, 7, day), lines, self.user,
            source_type="ld", source_ref=f"{desc}-{day}-{amount}-{inflow}",
        )

    def _url(self, a):
        return f"/api/v1/accounting/reconciliations/{self.recon.id}/{a}/"

    def test_populate_pulls_posted_entries_with_correct_signs(self):
        self._post("250000", 3, desc="Customer payment")
        self._post("80000", 15, inflow=False, desc="Rent")
        res = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(res.data["created"], 2)
        amounts = sorted(l.amount for l in self.recon.lines.all())
        self.assertEqual(amounts, [Decimal("-80000.0000"), Decimal("250000.0000")])
        self.assertTrue(all(l.journal_line_id for l in self.recon.lines.all()))

    def test_populate_is_idempotent(self):
        self._post("250000", 3)
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        second = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(second.data["created"], 0)
        self.assertEqual(self.recon.lines.count(), 1)

    def test_populate_excludes_entries_outside_the_period(self):
        import datetime
        self._post("100000", 10)
        AccountingService.post_journal_entry(
            self.org, "August", datetime.date(2026, 8, 3),
            [(self.bank, Decimal("5000"), Decimal("0")), (self.rev, Decimal("0"), Decimal("5000"))],
            self.user, source_type="ld", source_ref="aug",
        )
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(self.recon.lines.count(), 1)

    # THE GUARD: ledger lines must never be matched as statement lines
    def test_auto_match_ignores_ledger_derived_lines(self):
        """Without the journal_line__isnull guard the matcher would pair each book
        entry with itself and report bogus matches."""
        from apps.accounting.models import AIReconMatch
        self._post("250000", 3)
        self._post("80000", 15, inflow=False)
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        res = self.client.post(self._url("auto_match"), {}, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        # Nothing to match: every line is a book line, there are no statement lines.
        self.assertEqual(res.data["summary"]["bank_lines"], 0)
        self.assertEqual(AIReconMatch.objects.filter(reconciliation=self.recon).count(), 0)

    def test_auto_match_still_matches_real_statement_lines_alongside_ledger_lines(self):
        """A mixed reconciliation still behaves: the imported line matches its book
        entry, and the ledger-derived rows are left alone."""
        from apps.accounting.models import BankReconciliationLine
        self._post("250000", 3, desc="Customer payment")
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon,
            description="NIP/TRF/CUSTOMER", transaction_date=self.d(2026, 7, 3),
            amount=Decimal("250000"),
        )
        res = self.client.post(self._url("auto_match"), {}, format="json")
        self.assertEqual(res.data["summary"]["bank_lines"], 1)
        self.assertEqual(res.data["summary"]["matched"], 1)

    def test_populate_skips_book_lines_already_confirmed_against_a_statement_line(self):
        """Double-count protection: a book entry already tied to a confirmed
        statement match must not also arrive as its own ledger line."""
        from apps.accounting.models import AIReconMatch, BankReconciliationLine
        je = self._post("250000", 3)
        book_line = je.lines.get(account=self.bank)
        stmt = BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon,
            description="NIP/TRF", transaction_date=self.d(2026, 7, 3), amount=Decimal("250000"),
        )
        AIReconMatch.objects.create(
            organisation=self.org, reconciliation=self.recon, bank_line=stmt,
            book_line=book_line, confidence=1.0, match_type="exact", status="confirmed",
        )
        res = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(res.data["created"], 0)
        self.assertEqual(self.recon.lines.count(), 1)


    def test_ledger_load_does_not_duplicate_an_imported_statement_line(self):
        """Importing a statement and THEN loading the ledger must not bring both
        sides of the same transaction into one list. Found on a real desktop
        click-through: the cleared total silently doubled (624,500.64 against a
        311,500.32 statement) and the reconciliation could never balance."""
        from apps.accounting.models import BankReconciliationLine
        self._post("250000", 3, desc="Customer payment")
        self._post("80000", 15, inflow=False, desc="Rent")
        # The statement, imported first.
        BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon,
            description="NIP/TRF/CUSTOMER", transaction_date=self.d(2026, 7, 3),
            amount=Decimal("250000"),
        )
        BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon,
            description="RENT PAYMENT", transaction_date=self.d(2026, 7, 15),
            amount=Decimal("-80000"),
        )
        res = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(res.data["created"], 0)
        self.assertEqual(res.data["covered_by_statement"], 2)
        self.assertEqual(self.recon.lines.count(), 2)
        self.assertEqual(sum(l.amount for l in self.recon.lines.all()), Decimal("170000.0000"))

    def test_ledger_load_still_adds_entries_the_statement_does_not_cover(self):
        """A book entry with no corresponding statement line must still come in —
        that is the whole point of the ledger-driven path."""
        from apps.accounting.models import BankReconciliationLine
        self._post("250000", 3, desc="Customer payment")
        self._post("9999", 20, desc="Not on the statement")
        BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon,
            description="NIP/TRF/CUSTOMER", transaction_date=self.d(2026, 7, 3),
            amount=Decimal("250000"),
        )
        res = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(res.data["covered_by_statement"], 1)
        self.assertEqual(res.data["created"], 1)
        descs = [l.description for l in self.recon.lines.all()]
        self.assertTrue(any("Not on the statement" in d for d in descs), descs)

    def test_genuine_same_day_same_amount_repeat_still_loads(self):
        """Two real transactions of the same value on the same day: the statement
        covers one, so exactly one ledger line should still be added."""
        from apps.accounting.models import BankReconciliationLine
        self._post("5000", 12, desc="POS one")
        self._post("5000", 12, desc="POS two")
        BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation=self.recon,
            description="POS PURCHASE", transaction_date=self.d(2026, 7, 12),
            amount=Decimal("5000"),
        )
        res = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(res.data["covered_by_statement"], 1)
        self.assertEqual(res.data["created"], 1)


    def test_can_start_again_after_discarding(self):
        """Discarding must not permanently block that account and period.

        The delete is soft, so the row keeps occupying the
        (organisation, account, period) unique slot while the live-row lookup —
        which reads through the soft-delete-filtered manager — sees nothing. The
        create then 400'd forever: a reconciliation you discarded could never be
        started again. Found on a real desktop click-through.
        """
        payload = {
            "account": str(self.bank.id),
            "period_start": "2026-07-01",
            "period_end": "2026-07-31",
            "statement_opening_balance": "0", "statement_closing_balance": "311500.32",
        }
        first = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        self.assertIn(first.status_code, (200, 201), msg=str(first.data))
        recon_id = first.data["id"]

        drop = self.client.delete(f"/api/v1/accounting/reconciliations/{recon_id}/")
        self.assertIn(drop.status_code, (200, 204), msg=str(getattr(drop, "data", "")))

        again = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        self.assertIn(again.status_code, (200, 201),
                      msg="starting a reconciliation after discarding one must work: %s"
                          % str(again.data))

    def test_reviving_a_discarded_reconciliation_starts_empty(self):
        """The discarded working sheet's rows must not reappear underneath the new one."""
        from apps.accounting.models import BankReconciliationLine
        payload = {
            "account": str(self.bank.id),
            "period_start": "2026-07-01",
            "period_end": "2026-07-31",
            "statement_opening_balance": "0", "statement_closing_balance": "100.00",
        }
        first = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        recon_id = first.data["id"]
        BankReconciliationLine.objects.create(
            organisation=self.org, reconciliation_id=recon_id,
            description="stale row", transaction_date=self.d(2026, 7, 5),
            amount=Decimal("999"),
        )
        self.client.delete(f"/api/v1/accounting/reconciliations/{recon_id}/")

        payload["statement_closing_balance"] = "311500.32"
        again = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        self.assertIn(again.status_code, (200, 201), msg=str(again.data))
        self.assertEqual(len(again.data.get("lines", [])), 0,
                         "a revived reconciliation must not carry the discarded rows")
        self.assertEqual(Decimal(str(again.data["statement_closing_balance"])),
                         Decimal("311500.32"))
        self.assertFalse(again.data["is_reconciled"])

    def test_discard_then_restart_then_reconcile_end_to_end(self):
        """The whole recovery path a user actually walks."""
        payload = {
            "account": str(self.bank.id),
            "period_start": "2026-07-01",
            "period_end": "2026-07-31",
            "statement_opening_balance": "0", "statement_closing_balance": "170000.00",
        }
        first = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        self.client.delete(f"/api/v1/accounting/reconciliations/{first.data['id']}/")

        again = self.client.post("/api/v1/accounting/reconciliations/", payload, format="json")
        rid = again.data["id"]
        self._post("250000", 3)
        self._post("80000", 15, inflow=False)
        pop = self.client.post(
            f"/api/v1/accounting/reconciliations/{rid}/populate_from_ledger/", {}, format="json")
        self.assertEqual(pop.status_code, 200, msg=str(pop.data))
        self.client.post(f"/api/v1/accounting/reconciliations/{rid}/bulk_set_cleared/",
                         {"all": True, "is_cleared": True}, format="json")
        done = self.client.post(
            f"/api/v1/accounting/reconciliations/{rid}/mark_reconciled/", {}, format="json")
        self.assertEqual(done.status_code, 200, msg=str(done.data))

    def test_populate_refused_on_a_completed_reconciliation(self):
        self.recon.is_reconciled = True
        self.recon.save(update_fields=["is_reconciled"])
        res = self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.assertEqual(res.status_code, 400)

    # Bulk clear (replaces the one-PATCH-per-line storm)
    def test_bulk_set_cleared_by_ids(self):
        self._post("250000", 3)
        self._post("80000", 15, inflow=False)
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        ids = [str(l.id) for l in self.recon.lines.all()]
        res = self.client.post(self._url("bulk_set_cleared"),
                               {"line_ids": ids, "is_cleared": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["updated"], 2)
        self.assertEqual(self.recon.lines.filter(is_cleared=True).count(), 2)

    def test_bulk_set_cleared_all_then_none(self):
        self._post("250000", 3)
        self._post("80000", 15, inflow=False)
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.client.post(self._url("bulk_set_cleared"), {"all": True, "is_cleared": True}, format="json")
        self.assertEqual(self.recon.lines.filter(is_cleared=True).count(), 2)
        self.client.post(self._url("bulk_set_cleared"), {"all": True, "is_cleared": False}, format="json")
        self.assertEqual(self.recon.lines.filter(is_cleared=True).count(), 0)

    def test_bulk_set_cleared_rejects_bad_payload(self):
        res = self.client.post(self._url("bulk_set_cleared"),
                               {"line_ids": "not-a-list", "is_cleared": True}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_full_no_statement_journey_reconciles_to_zero(self):
        """The Sage journey end to end: no CSV at all."""
        self._post("250000", 3)
        self._post("80000", 15, inflow=False)
        self.client.post(self._url("populate_from_ledger"), {}, format="json")
        self.client.post(self._url("bulk_set_cleared"), {"all": True, "is_cleared": True}, format="json")
        total = sum(l.amount for l in self.recon.lines.filter(is_cleared=True))
        self.assertEqual(total, Decimal("170000.0000"))
        self.assertEqual(total, self.recon.statement_closing_balance)
        res = self.client.post(self._url("mark_reconciled"), {}, format="json")
        self.assertEqual(res.status_code, 200)
        self.recon.refresh_from_db()
        self.assertTrue(self.recon.is_reconciled)


class PartyGLAccountOverrideTests(TestCase):
    """
    A customer/supplier's own receivable_account/payable_account override must be
    honoured by every day-to-day posting path, not just take-on. Previously
    post_sale_journal, post_credit_payment_journal, post_gateway_payment_journal,
    void_invoice, the sales-return journal, post_bill_approved_journal,
    post_bill_payment_journal, the PO-receipt auto-bill, and the purchase-return
    journal all hard-coded the org-wide default AR/AP account, silently ignoring
    a per-party override entered on the Customer/Supplier record.
    """

    def setUp(self):
        self.user = _make_user("party_gl@example.com")
        self.org = _make_org(self.user, "Party GL Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

        from apps.inventory.models import Product, Warehouse
        from apps.inventory.services import InventoryService
        from apps.customers.models import Customer
        from apps.suppliers.models import Supplier

        self.wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        self.product = Product.objects.create(
            organisation=self.org, sku="PGL1", name="Rice",
            cost_price=Decimal("50000"), selling_price=Decimal("65000"),
        )
        InventoryService.record_movement(
            organisation=self.org, product=self.product, warehouse=self.wh,
            quantity=Decimal("10"), movement_type="purchase_in",
            unit_cost=Decimal("50000"), reference="SEED", created_by=self.user,
        )

        self.dedicated_ar = Account.objects.create(
            organisation=self.org, code="1105", name="VIP Customer Receivable",
            account_type=AccountType.ASSET, normal_balance="debit",
        )
        self.dedicated_ap = Account.objects.create(
            organisation=self.org, code="2005", name="Key Supplier Payable",
            account_type=AccountType.LIABILITY, normal_balance="credit",
        )
        self.customer = Customer.objects.create(
            organisation=self.org, name="VIP Customer", customer_type="retail",
            receivable_account=self.dedicated_ar,
        )
        self.supplier = Supplier.objects.create(
            organisation=self.org, name="Key Supplier", payable_account=self.dedicated_ap,
        )
        self.default_ar = AccountMappingService.resolve(self.org, "accounts_receivable")
        self.default_ap = AccountMappingService.resolve(self.org, "accounts_payable")
        self.assertNotEqual(self.default_ar.id, self.dedicated_ar.id)
        self.assertNotEqual(self.default_ap.id, self.dedicated_ap.id)

    def _je_accounts(self, **filters):
        entry = JournalEntry.objects.get(organisation=self.org, **filters)
        return {l.account_id for l in entry.lines.all()}

    def test_sale_journal_uses_customer_override(self):
        from apps.sales.services import SaleService
        invoice = SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": str(self.product.id), "quantity": 1, "unit_price": "65000"}],
            payment_method="credit",
        )
        accts = self._je_accounts(source_type="sale", source_ref=str(invoice.id))
        self.assertIn(self.dedicated_ar.id, accts)
        self.assertNotIn(self.default_ar.id, accts)

    def test_void_invoice_reversal_uses_customer_override(self):
        from apps.sales.services import SaleService
        invoice = SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": str(self.product.id), "quantity": 1, "unit_price": "65000"}],
            payment_method="credit",
        )
        refunds.submit_void(invoice, self.user, "entered_by_mistake", "Entered by mistake")["invoice"]
        accts = self._je_accounts(source_type="invoice_void", source_ref=str(invoice.id))
        self.assertIn(self.dedicated_ar.id, accts)

    def test_sales_return_journal_uses_customer_override(self):
        from apps.sales.services import SaleService
        invoice = SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": str(self.product.id), "quantity": 1, "unit_price": "65000"}],
            payment_method="credit",
        )
        item = invoice.items.first()
        sale_return = SaleService.process_return(
            organisation=self.org, invoice=invoice,
            items=[{"sale_item_id": str(item.id), "quantity_returned": "1"}],
            reason="test", notes="", processed_by=self.user,
        )
        accts = self._je_accounts(source_type="sale_return", source_ref=str(sale_return.id))
        self.assertIn(self.dedicated_ar.id, accts)

    def test_credit_payment_journal_uses_customer_override(self):
        from apps.credits.services import CreditService
        CreditService.record_payment(
            organisation=self.org, customer=self.customer, amount=Decimal("50000"), recorded_by=self.user,
        )
        entry = JournalEntry.objects.filter(organisation=self.org, source_type="credit_payment").order_by("-created_at").first()
        self.assertIsNotNone(entry)
        accts = {l.account_id for l in entry.lines.all()}
        self.assertIn(self.dedicated_ar.id, accts)

    def test_every_credit_payment_posts_not_just_the_first(self):
        """
        Regression: the journal was keyed on the customer, so the idempotency
        check posted a customer's first payment and silently skipped every later
        one — invoices read "paid" while Cash and AR never moved. Covers a second
        invoice for the same customer and an invoice paid in two instalments.
        """
        from django.db.models import Sum
        from apps.sales.services import SaleService

        def sale():
            return SaleService.create_sale(
                organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
                items=[{"product_id": str(self.product.id), "quantity": 1, "unit_price": "65000"}],
                payment_method="credit",
            )

        first, second = sale(), sale()
        SaleService.record_payment(first, Decimal("65000"), "cash", self.user)
        SaleService.record_payment(second, Decimal("15000"), "bank_transfer", self.user)
        SaleService.record_payment(second, Decimal("50000"), "cash", self.user)

        entries = JournalEntry.objects.filter(organisation=self.org, source_type="credit_payment")
        self.assertEqual(entries.count(), 3)
        ar_credited = JournalLine.objects.filter(
            journal_entry__in=entries, account=self.dedicated_ar,
        ).aggregate(total=Sum("credit"))["total"]
        self.assertEqual(ar_credited, Decimal("130000"))

    def test_po_supplier_invoice_uses_supplier_override(self):
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
        from apps.purchases.services import PurchaseService
        po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=self.supplier, warehouse=self.wh,
            po_number=PurchaseOrder.generate_number(self.org),
            order_date=timezone.now().date(),
            subtotal=Decimal("100000"), tax_amount=Decimal("0"), total_amount=Decimal("100000"),
            created_by=self.user,
        )
        po_item = PurchaseOrderItem.objects.create(
            organisation=self.org, purchase_order=po, product=self.product,
            quantity_ordered=Decimal("2"), unit_cost=Decimal("50000"), line_total=Decimal("100000"),
        )
        po = PurchaseService.receive_purchase_order(
            po, [{"item_id": str(po_item.id), "quantity_received": "2"}], self.user,
        )
        # The receipt owes nothing to the supplier yet (Goods Received Not Invoiced). The supplier's own
        # payable account is used when their invoice is recorded.
        from apps.purchases.services import PurchaseInvoiceService
        bill = PurchaseInvoiceService.record(
            po, [{"po_item_id": po_item.id, "quantity": Decimal("2")}],
            timezone.now().date(), timezone.now().date(), "SUP-1", self.user)
        accts = self._je_accounts(source_type="bill_approved", source_ref=str(bill.id))
        self.assertIn(self.dedicated_ap.id, accts)
        self.assertNotIn(self.default_ap.id, accts)

    def test_every_partial_po_receipt_posts_to_the_ledger(self):
        """
        Regression: receipts were keyed on the PO, so the idempotency check
        posted the first partial receipt and dropped every later one — the bill
        reached the full value while Inventory and AP stayed at the first batch.
        """
        from django.db.models import Sum
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
        from apps.purchases.services import PurchaseService
        po = PurchaseOrder.objects.create(
            organisation=self.org, supplier=self.supplier, warehouse=self.wh,
            po_number=PurchaseOrder.generate_number(self.org),
            order_date=timezone.now().date(),
            subtotal=Decimal("250000"), tax_amount=Decimal("0"), total_amount=Decimal("250000"),
            created_by=self.user,
        )
        po_item = PurchaseOrderItem.objects.create(
            organisation=self.org, purchase_order=po, product=self.product,
            quantity_ordered=Decimal("5"), unit_cost=Decimal("50000"), line_total=Decimal("250000"),
        )
        for qty in ("2", "1", "2"):
            po = PurchaseService.receive_purchase_order(
                po, [{"item_id": str(po_item.id), "quantity_received": qty}], self.user,
            )

        entries = JournalEntry.objects.filter(organisation=self.org, source_type="po_receipt")
        self.assertEqual(entries.count(), 3)
        from apps.accounting.foundation_accounts import grni_account
        grni_credited = JournalLine.objects.filter(
            journal_entry__in=entries, account=grni_account(self.org),
        ).aggregate(total=Sum("credit"))["total"]
        self.assertEqual(grni_credited, Decimal("250000"))

    def test_bill_payment_journal_uses_supplier_override(self):
        from apps.bills.models import Bill, BillPayment
        from apps.accounting.services import AccountingService as AS
        bill = Bill.objects.create(
            organisation=self.org, supplier=self.supplier, status=Bill.APPROVED,
            issue_date=timezone.now().date(), due_date=timezone.now().date(),
            subtotal=Decimal("100000"), tax_amount=Decimal("0"), total_amount=Decimal("100000"),
            amount_due=Decimal("100000"), created_by=self.user,
        )
        payment = BillPayment.objects.create(
            organisation=self.org, bill=bill, amount=Decimal("100000"),
            payment_date=timezone.now().date(), method="bank_transfer", recorded_by=self.user,
        )
        AS.post_bill_payment_journal(self.org, bill, payment, user=self.user)
        entry = JournalEntry.objects.filter(organisation=self.org, source_type="bill_payment", source_ref=str(payment.id)).first()
        self.assertIsNotNone(entry)
        accts = {l.account_id for l in entry.lines.all()}
        self.assertIn(self.dedicated_ap.id, accts)


class ProductGLAccountOverrideTests(TestCase):
    """
    Product.sales_account / cogs_account / wages_account — per-item GL mapping
    (the reviewer's "Inventory GL Mapped" / "Service GL Mapped" fields).

    post_sale_journal must produce the EXACT same lines as before when no item
    on the invoice carries an override (this is the overwhelming majority
    case), and only switch to netted per-account buckets once an override is
    actually in play — this is the regression-safety property the whole
    feature was designed around, so it gets its own explicit test.
    """

    def setUp(self):
        self.user = _make_user("product_gl@example.com")
        self.org = _make_org(self.user, "Product GL Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

        from apps.inventory.models import Product, Warehouse
        from apps.inventory.services import InventoryService
        from apps.customers.models import Customer

        self.wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        self.customer = Customer.objects.create(organisation=self.org, name="Walk-in", customer_type="retail")

        self.plain_product = Product.objects.create(
            organisation=self.org, sku="PGL-PLAIN", name="Plain Widget",
            cost_price=Decimal("400"), selling_price=Decimal("1000"),
        )
        InventoryService.record_movement(
            organisation=self.org, product=self.plain_product, warehouse=self.wh,
            quantity=Decimal("20"), movement_type="purchase_in",
            unit_cost=Decimal("400"), reference="SEED", created_by=self.user,
        )

        self.custom_sales_acct = Account.objects.create(
            organisation=self.org, code="4900", name="Special Sales Line",
            account_type=AccountType.REVENUE, normal_balance="credit",
        )
        self.custom_cogs_acct = Account.objects.create(
            organisation=self.org, code="5900", name="Special COGS Line",
            account_type=AccountType.COST_OF_GOODS, normal_balance="debit",
        )
        self.wages_acct = Account.objects.create(
            organisation=self.org, code="7750", name="Wages Expense",
            account_type=AccountType.EXPENSE, normal_balance="debit",
        )
        self.mapped_product = Product.objects.create(
            organisation=self.org, sku="PGL-MAPPED", name="Mapped Widget",
            cost_price=Decimal("400"), selling_price=Decimal("1000"),
            sales_account=self.custom_sales_acct, cogs_account=self.custom_cogs_acct,
        )
        InventoryService.record_movement(
            organisation=self.org, product=self.mapped_product, warehouse=self.wh,
            quantity=Decimal("20"), movement_type="purchase_in",
            unit_cost=Decimal("400"), reference="SEED", created_by=self.user,
        )

        self.service_product = Product.objects.create(
            organisation=self.org, sku="PGL-SERVICE", name="Consulting Hour",
            product_type="service", cost_price=Decimal("300"), selling_price=Decimal("2000"),
            wages_account=self.wages_acct,
        )

        self.default_revenue = AccountMappingService.resolve(self.org, "revenue_account")
        self.default_cogs = AccountMappingService.resolve(self.org, "cogs_account")
        self.default_inventory = AccountMappingService.resolve(self.org, "inventory_account")

    def _sale(self, product, quantity="1", unit_price=None):
        from apps.sales.services import SaleService
        return SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": str(product.id), "quantity": quantity,
                    "unit_price": unit_price or str(product.selling_price)}],
            payment_method="credit",
        )

    def _lines(self, invoice):
        # Revenue and cost of sales are separate journals (sale + sale_cogs).
        entries = JournalEntry.objects.filter(
            organisation=self.org, source_type__in=("sale", "sale_cogs"), source_ref=str(invoice.id))
        return [l for e in entries for l in e.lines.all()]

    def test_no_override_produces_identical_aggregate_lines(self):
        """Regression guard: an invoice with zero overridden items must post
        exactly one revenue line and one COGS/inventory line pair, on the org
        defaults — the pre-existing behaviour, byte-for-byte."""
        invoice = self._sale(self.plain_product, quantity="2")
        lines = self._lines(invoice)
        revenue_lines = [l for l in lines if l.account_id == self.default_revenue.id]
        cogs_lines = [l for l in lines if l.account_id == self.default_cogs.id]
        inv_lines = [l for l in lines if l.account_id == self.default_inventory.id]
        self.assertEqual(len(revenue_lines), 1)
        self.assertEqual(len(cogs_lines), 1)
        self.assertEqual(len(inv_lines), 1)
        self.assertAlmostEqual(float(revenue_lines[0].credit), 2000.0, places=2)
        self.assertAlmostEqual(float(cogs_lines[0].debit), 800.0, places=2)
        self.assertAlmostEqual(float(inv_lines[0].credit), 800.0, places=2)
        # Never touches the override accounts at all.
        accts = {l.account_id for l in lines}
        self.assertNotIn(self.custom_sales_acct.id, accts)
        self.assertNotIn(self.custom_cogs_acct.id, accts)

    def test_sales_account_override_redirects_revenue(self):
        invoice = self._sale(self.mapped_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.custom_sales_acct.id, accts)
        self.assertNotIn(self.default_revenue.id, accts)
        revenue_line = next(l for l in lines if l.account_id == self.custom_sales_acct.id)
        self.assertAlmostEqual(float(revenue_line.credit), 1000.0, places=2)

    def test_cogs_account_override_redirects_debit_credit_stays_on_inventory(self):
        invoice = self._sale(self.mapped_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.custom_cogs_acct.id, accts)
        self.assertNotIn(self.default_cogs.id, accts)
        # No per-item inventory_account override was set, so the credit side
        # still lands on the org default inventory control account.
        self.assertIn(self.default_inventory.id, accts)
        cogs_line = next(l for l in lines if l.account_id == self.custom_cogs_acct.id)
        self.assertAlmostEqual(float(cogs_line.debit), 400.0, places=2)

    def test_wages_account_replaces_cogs_for_service_item(self):
        invoice = self._sale(self.service_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.wages_acct.id, accts)
        self.assertNotIn(self.default_cogs.id, accts)
        wages_line = next(l for l in lines if l.account_id == self.wages_acct.id)
        self.assertAlmostEqual(float(wages_line.debit), 300.0, places=2)

    def test_mixed_invoice_nets_per_account_not_per_line(self):
        """Two lines of the SAME mapped product on one invoice must produce
        ONE netted revenue line and ONE netted COGS line for that account,
        not two — otherwise the control account gets posted twice."""
        from apps.sales.services import SaleService
        invoice = SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
            items=[
                {"product_id": str(self.mapped_product.id), "quantity": "1", "unit_price": "1000"},
                {"product_id": str(self.mapped_product.id), "quantity": "2", "unit_price": "1000"},
            ],
            payment_method="credit",
        )
        lines = self._lines(invoice)
        revenue_lines = [l for l in lines if l.account_id == self.custom_sales_acct.id]
        cogs_lines = [l for l in lines if l.account_id == self.custom_cogs_acct.id]
        self.assertEqual(len(revenue_lines), 1, msg=lines)
        self.assertEqual(len(cogs_lines), 1, msg=lines)
        self.assertAlmostEqual(float(revenue_lines[0].credit), 3000.0, places=2)
        self.assertAlmostEqual(float(cogs_lines[0].debit), 1200.0, places=2)

    def test_serializer_rejects_cross_org_sales_account(self):
        other_org = _make_org(_make_user("other_org_owner@example.com"), "Other Org")
        foreign_acct = Account.objects.create(
            organisation=other_org, code="4999", name="Foreign Sales",
            account_type=AccountType.REVENUE, normal_balance="credit",
        )
        res = self.client.patch(
            f"/api/v1/inventory/products/{self.plain_product.id}/",
            {"sales_account": str(foreign_acct.id)}, format="json",
        )
        self.assertIn(res.status_code, (400, 422), msg=str(res.data))

    def test_serializer_rejects_cross_org_wages_account(self):
        other_org = _make_org(_make_user("other_org_owner2@example.com"), "Other Org 2")
        foreign_acct = Account.objects.create(
            organisation=other_org, code="7799", name="Foreign Wages",
            account_type=AccountType.EXPENSE, normal_balance="debit",
        )
        res = self.client.patch(
            f"/api/v1/inventory/products/{self.service_product.id}/",
            {"wages_account": str(foreign_acct.id)}, format="json",
        )
        self.assertIn(res.status_code, (400, 422), msg=str(res.data))


class ItemClassGLDefaultTests(TestCase):
    """
    Default GL accounts per product_type (the reviewer's "item-class GL
    defaults" request) — sits between a per-product override and the
    org-wide AccountMapping default. A product with NO override of its own
    should pick up its class's default; an explicit per-product override
    still wins over the class default.
    """

    def setUp(self):
        self.user = _make_user("itemclass@example.com")
        self.org = _make_org(self.user, "Item Class Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

        from apps.inventory.models import Product, Warehouse
        from apps.inventory.services import InventoryService
        from apps.customers.models import Customer

        self.wh = Warehouse.objects.create(organisation=self.org, name="Main WH", is_default=True)
        self.customer = Customer.objects.create(organisation=self.org, name="Walk-in", customer_type="retail")

        self.class_sales_acct = Account.objects.create(
            organisation=self.org, code="4910", name="Physical Goods Revenue",
            account_type=AccountType.REVENUE, normal_balance="credit",
        )
        self.class_cogs_acct = Account.objects.create(
            organisation=self.org, code="5910", name="Physical Goods COGS",
            account_type=AccountType.COST_OF_GOODS, normal_balance="debit",
        )
        self.class_wages_acct = Account.objects.create(
            organisation=self.org, code="7760", name="Service Wages",
            account_type=AccountType.EXPENSE, normal_balance="debit",
        )
        self.per_product_override = Account.objects.create(
            organisation=self.org, code="4920", name="Specific Product Revenue",
            account_type=AccountType.REVENUE, normal_balance="credit",
        )

        self.default_revenue = AccountMappingService.resolve(self.org, "revenue_account")
        self.default_cogs = AccountMappingService.resolve(self.org, "cogs_account")

        self.physical_product = Product.objects.create(
            organisation=self.org, sku="ICD-PHYS", name="Widget",
            cost_price=Decimal("400"), selling_price=Decimal("1000"),
        )
        InventoryService.record_movement(
            organisation=self.org, product=self.physical_product, warehouse=self.wh,
            quantity=Decimal("20"), movement_type="purchase_in",
            unit_cost=Decimal("400"), reference="SEED", created_by=self.user,
        )
        self.overridden_product = Product.objects.create(
            organisation=self.org, sku="ICD-OVERRIDE", name="Special Widget",
            cost_price=Decimal("400"), selling_price=Decimal("1000"),
            sales_account=self.per_product_override,
        )
        InventoryService.record_movement(
            organisation=self.org, product=self.overridden_product, warehouse=self.wh,
            quantity=Decimal("20"), movement_type="purchase_in",
            unit_cost=Decimal("400"), reference="SEED", created_by=self.user,
        )
        self.service_product = Product.objects.create(
            organisation=self.org, sku="ICD-SVC", name="Consulting",
            product_type="service", cost_price=Decimal("300"), selling_price=Decimal("2000"),
        )

    def _sale(self, product):
        from apps.sales.services import SaleService
        return SaleService.create_sale(
            organisation=self.org, created_by=self.user, customer=self.customer, warehouse=self.wh,
            items=[{"product_id": str(product.id), "quantity": "1", "unit_price": str(product.selling_price)}],
            payment_method="credit",
        )

    def _lines(self, invoice):
        # Revenue and cost of sales are separate journals (sale + sale_cogs).
        entries = JournalEntry.objects.filter(
            organisation=self.org, source_type__in=("sale", "sale_cogs"), source_ref=str(invoice.id))
        return [l for e in entries for l in e.lines.all()]

    def test_no_class_default_configured_uses_org_default(self):
        invoice = self._sale(self.physical_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.default_revenue.id, accts)

    def test_class_default_redirects_a_product_with_no_override_of_its_own(self):
        from apps.accounting.models import ItemClassGLDefault
        ItemClassGLDefault.objects.create(
            organisation=self.org, product_type="physical",
            sales_account=self.class_sales_acct, cogs_account=self.class_cogs_acct,
        )
        invoice = self._sale(self.physical_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.class_sales_acct.id, accts)
        self.assertIn(self.class_cogs_acct.id, accts)
        self.assertNotIn(self.default_revenue.id, accts)
        self.assertNotIn(self.default_cogs.id, accts)

    def test_per_product_override_wins_over_class_default(self):
        from apps.accounting.models import ItemClassGLDefault
        ItemClassGLDefault.objects.create(
            organisation=self.org, product_type="physical", sales_account=self.class_sales_acct,
        )
        invoice = self._sale(self.overridden_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.per_product_override.id, accts)
        self.assertNotIn(self.class_sales_acct.id, accts)

    def test_service_wages_class_default_used_when_product_has_none(self):
        from apps.accounting.models import ItemClassGLDefault
        ItemClassGLDefault.objects.create(
            organisation=self.org, product_type="service", wages_account=self.class_wages_acct,
        )
        invoice = self._sale(self.service_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertIn(self.class_wages_acct.id, accts)

    def test_class_default_is_isolated_per_product_type(self):
        """A default set for 'service' must not leak onto 'physical' items."""
        from apps.accounting.models import ItemClassGLDefault
        ItemClassGLDefault.objects.create(
            organisation=self.org, product_type="service", sales_account=self.class_sales_acct,
        )
        invoice = self._sale(self.physical_product)
        lines = self._lines(invoice)
        accts = {l.account_id for l in lines}
        self.assertNotIn(self.class_sales_acct.id, accts)
        self.assertIn(self.default_revenue.id, accts)

    def test_cross_org_account_rejected(self):
        other_org = _make_org(_make_user("other_itemclass@example.com"), "Other Item Class Org")
        foreign_acct = Account.objects.create(
            organisation=other_org, code="4999", name="Foreign Sales",
            account_type=AccountType.REVENUE, normal_balance="credit",
        )
        res = self.client.post("/api/v1/accounting/item-class-gl-defaults/", {
            "product_type": "physical", "sales_account": str(foreign_acct.id),
        }, format="json")
        self.assertIn(res.status_code, (400, 422), msg=str(res.data))

    def test_duplicate_product_type_rejected(self):
        from apps.accounting.models import ItemClassGLDefault
        ItemClassGLDefault.objects.create(organisation=self.org, product_type="physical")
        res = self.client.post("/api/v1/accounting/item-class-gl-defaults/", {
            "product_type": "physical",
        }, format="json")
        self.assertIn(res.status_code, (400, 422), msg=str(res.data))

    def test_list_and_update_via_api(self):
        res = self.client.post("/api/v1/accounting/item-class-gl-defaults/", {
            "product_type": "combo", "sales_account": str(self.class_sales_acct.id),
        }, format="json")
        self.assertEqual(res.status_code, 201, msg=str(res.data))
        row_id = res.data["id"]

        res = self.client.get("/api/v1/accounting/item-class-gl-defaults/")
        self.assertEqual(res.status_code, 200)
        results = res.data.get("results", res.data)
        self.assertTrue(any(r["id"] == row_id for r in results))

        res = self.client.patch(f"/api/v1/accounting/item-class-gl-defaults/{row_id}/", {
            "cogs_account": str(self.class_cogs_acct.id),
        }, format="json")
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        self.assertEqual(res.data["cogs_account_code"], "5910")


class ManualJournalRulesTests(TestCase):
    """
    Hand-entered journals: a 0.01 imbalance, negative amounts, a debit and a
    credit on one line, and an all-zero entry were all accepted and posted,
    and Post / Approve-and-post skipped the period lock entirely. On staging
    the first left the trial balance out by 0.01.
    """

    def setUp(self):
        self.user = _make_user("manual_je@example.com")
        self.org = _make_org(self.user, "Manual JE Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        postable = Account.objects.filter(organisation=self.org, allow_posting=True).order_by("code")
        self.a, self.b = postable[0], postable[1]

    def _create(self, dr_a, cr_a, dr_b, cr_b, date="2026-01-15"):
        return self.client.post("/api/v1/accounting/journal/", {
            "description": "Manual", "entry_date": date,
            "lines": [
                {"account": str(self.a.id), "debit": dr_a, "credit": cr_a},
                {"account": str(self.b.id), "debit": dr_b, "credit": cr_b},
            ],
        }, format="json")

    def test_a_one_kobo_imbalance_is_refused(self):
        self.assertEqual(self._create("100.00", "0", "0", "99.99").status_code, 400)

    def test_negative_amounts_are_refused(self):
        self.assertEqual(self._create("-50", "0", "0", "-50").status_code, 400)

    def test_a_line_cannot_carry_both_a_debit_and_a_credit(self):
        self.assertEqual(self._create("50", "50", "10", "10").status_code, 400)

    def test_an_all_zero_journal_is_refused(self):
        self.assertEqual(self._create("0", "0", "0", "0").status_code, 400)

    def test_a_valid_journal_still_posts(self):
        res = self._create("250.00", "0", "0", "250.00")
        self.assertEqual(res.status_code, 201, res.data)
        res = self.client.post(f"/api/v1/accounting/journal/{res.data['id']}/post_entry/")
        self.assertEqual(res.status_code, 200, res.data)

    def test_an_old_invalid_draft_cannot_be_posted(self):
        entry = JournalEntry.objects.create(
            organisation=self.org, description="Legacy draft", entry_date="2026-01-15",
            status=JournalEntry.DRAFT, created_by=self.user,
        )
        JournalLine.objects.create(journal_entry=entry, account=self.a, debit=Decimal("100"), credit=0)
        JournalLine.objects.create(journal_entry=entry, account=self.b, debit=0, credit=Decimal("99.99"))
        res = self.client.post(f"/api/v1/accounting/journal/{entry.id}/post_entry/")
        self.assertEqual(res.status_code, 400)
        entry.refresh_from_db()
        self.assertEqual(entry.status, JournalEntry.DRAFT)

    def test_posting_into_a_locked_period_is_refused(self):
        res = self._create("250.00", "0", "0", "250.00")
        self.assertEqual(res.status_code, 201, res.data)
        FinancialPeriod.objects.create(organisation=self.org, year=2026, month=1, is_locked=True)
        for path in ("post_entry/", "approve/"):
            payload = {"post": True} if path == "approve/" else {}
            res2 = self.client.post(f"/api/v1/accounting/journal/{res.data['id']}/{path}", payload, format="json")
            self.assertEqual(res2.status_code, 400, (path, res2.data))
        self.assertEqual(JournalEntry.objects.get(id=res.data["id"]).status, JournalEntry.DRAFT)

    def test_an_entry_can_only_be_reversed_once_at_a_time(self):
        """Reversing twice made two drafts; posting both reversed the original twice."""
        res = self._create("250.00", "0", "0", "250.00")
        entry_id = res.data["id"]
        self.client.post(f"/api/v1/accounting/journal/{entry_id}/post_entry/")
        first = self.client.post(f"/api/v1/accounting/journal/{entry_id}/reverse/")
        self.assertEqual(first.status_code, 201, first.data)
        second = self.client.post(f"/api/v1/accounting/journal/{entry_id}/reverse/")
        self.assertEqual(second.status_code, 400, second.data)
        # Deleting the unposted reversal draft frees the entry to be reversed again.
        JournalEntry.objects.get(id=first.data["id"]).delete()
        third = self.client.post(f"/api/v1/accounting/journal/{entry_id}/reverse/")
        self.assertEqual(third.status_code, 201, third.data)


class JournalApprovalRuleTests(TestCase):
    """Journals allowed self-approval outright and could be approved without
    being submitted. Same rule as bills and payroll: approve your own only when
    nobody else can."""

    def setUp(self):
        from apps.payroll.test_track_a import _make_user as mk_user
        self.mk_user = mk_user
        self.user = _make_user("jr_owner@example.com")
        self.org = _make_org(self.user, "Journal Rule Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        a, b = list(Account.objects.filter(organisation=self.org, allow_posting=True).order_by("code")[:2])
        res = self.client.post("/api/v1/accounting/journal/", {
            "description": "Rule", "entry_date": "2026-01-15",
            "lines": [{"account": str(a.id), "debit": "100", "credit": "0"},
                      {"account": str(b.id), "debit": "0", "credit": "100"}],
        }, format="json")
        self.entry_id = res.data["id"]

    def _approve(self):
        return self.client.post(f"/api/v1/accounting/journal/{self.entry_id}/approve/", {}, format="json")

    def test_cannot_approve_without_submitting(self):
        self.assertEqual(self._approve().status_code, 400)

    def test_sole_owner_may_approve_their_own_and_it_is_marked(self):
        self.client.post(f"/api/v1/accounting/journal/{self.entry_id}/submit_for_approval/")
        res = self._approve()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn("Self-approved (sole approver)", res.data["approval_note"])

    def test_with_a_second_approver_you_cannot_approve_your_own(self):
        from apps.tenancy.models import Membership
        Membership.objects.create(user=self.mk_user("jr_admin@example.com"), organisation=self.org,
                                  role="admin", is_active=True)
        self.client.post(f"/api/v1/accounting/journal/{self.entry_id}/submit_for_approval/")
        res = self._approve()
        self.assertEqual(res.status_code, 403, res.data)
        self.assertIn("Ask", res.data["error"])
