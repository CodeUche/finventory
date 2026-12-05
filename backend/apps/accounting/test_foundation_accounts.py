"""
0.4.3 foundation accounts: new organisations get them, existing organisations
are backfilled additively and idempotently, own mappings are never overwritten,
other organisations are never touched, and the reports classify them correctly.
"""

import importlib
from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from apps.accounting import foundation_accounts as fa
from apps.accounting.exceptions import GLAccountNotConfigured
from apps.accounting.models import Account, AccountMapping, AccountType
from apps.accounting.services import AccountingService, AccountMappingService
from apps.authentication.models import User
from apps.reports.services import ReportService
from apps.tenancy.services import OrganisationService

D = Decimal

EXPECTED = {
    # role: (code, account type)
    "wht_receivable_account": ("1470", AccountType.ASSET),
    "customer_refunds_payable_account": ("2060", AccountType.LIABILITY),
    "grni_account": ("2070", AccountType.LIABILITY),
    "undeposited_funds_account": ("1010", AccountType.ASSET),
    "gateway_clearing_account": ("1020", AccountType.ASSET),
    "gateway_fees_account": ("6510", AccountType.EXPENSE),
    "shipping_income_account": ("4090", AccountType.REVENUE),
    "casualty_loss_account": ("6900", AccountType.EXPENSE),
    "wht_account": ("2400", AccountType.LIABILITY),
    "income_tax_payable_account": ("2150", AccountType.LIABILITY),
    "opening_balance_equity_account": ("3900", AccountType.EQUITY),
}

ACCESSORS = {
    "wht_receivable_account": fa.wht_receivable_account,
    "customer_refunds_payable_account": fa.customer_refunds_payable_account,
    "grni_account": fa.grni_account,
    "undeposited_funds_account": fa.undeposited_funds_account,
    "gateway_clearing_account": fa.gateway_clearing_account,
    "gateway_fees_account": fa.gateway_fees_account,
    "shipping_income_account": fa.delivery_income_account,
    "casualty_loss_account": fa.casualty_loss_account,
    "wht_account": fa.wht_payable_account,
    "income_tax_payable_account": fa.income_tax_payable_account,
    "opening_balance_equity_account": fa.opening_balance_equity_account,
}


def make_org(tag):
    user = User.objects.create_user(
        email=f"found_{tag}@example.com", password="TestPass123!",
        first_name="F", last_name=tag, is_verified=True,
    )
    org = OrganisationService.create_organisation(
        name=f"Foundation {tag}", owner=user, extra={"currency": "NGN", "country": "NG"})
    return org, user


def strip_to_old_chart(org):
    """Make an organisation look like one created before 0.4.3: drop the new
    accounts (keeping 2400 / 3900 / delivery which older charts had or not) and
    clear the new mapping roles."""
    mapping = AccountMapping.objects.get(organisation=org)
    for role in EXPECTED:
        setattr(mapping, role, None)
    mapping.save()
    Account.objects.filter(
        organisation=org, code__in=["1470", "2060", "2070", "1010", "1020", "6510", "4090", "6900", "2150"],
    ).delete()


class NewOrganisation(TestCase):
    def test_new_org_gets_every_account_and_mapping(self):
        org, _ = make_org("new")
        mapping = AccountMapping.objects.get(organisation=org)
        for role, (code, acct_type) in EXPECTED.items():
            acct = getattr(mapping, role)
            self.assertIsNotNone(acct, role)
            self.assertEqual(acct.code, code, role)
            self.assertEqual(acct.account_type, acct_type, role)
            self.assertEqual(acct.organisation_id, org.id)
            self.assertTrue(acct.is_active)

    def test_delivery_income_account_is_created_and_mapped(self):
        """0.4.3 delivery-VAT work package: delivery posts to its own account, so the role is mapped
        (it was created but left unmapped by the foundation, which kept delivery inside plain revenue)."""
        org, _ = make_org("deliv")
        acct = Account.objects.get(organisation=org, code="4090")
        self.assertEqual((acct.name, acct.account_type, acct.normal_balance), ("Delivery Income", "revenue", "credit"))
        self.assertEqual(AccountMapping.objects.get(organisation=org).shipping_income_account_id, acct.id)
        self.assertEqual(fa.delivery_income_account(org).id, acct.id)

    def test_normal_balance_and_group_are_set_for_correct_classification(self):
        org, _ = make_org("cls")
        by_code = {a.code: a for a in Account.objects.filter(organisation=org)}
        for code in ("1470", "1010", "1020", "6510", "6900"):
            self.assertEqual(by_code[code].normal_balance, "debit", code)
        for code in ("2060", "2070", "2150", "4090"):
            self.assertEqual(by_code[code].normal_balance, "credit", code)
        self.assertEqual(by_code["1470"].account_group, "Asset")
        self.assertEqual(by_code["2060"].account_group, "Liabilities")
        self.assertEqual(by_code["6900"].account_group, "Expenses")
        self.assertEqual(by_code["4090"].account_group, "Income")
        self.assertEqual(by_code["1470"].sub_type.name, "Other Current Asset")

    def test_existing_accounts_are_not_renamed_or_renumbered(self):
        org, _ = make_org("keep")
        self.assertEqual(Account.objects.get(organisation=org, code="1450").name, "Employee Salary Advances")
        self.assertEqual(Account.objects.get(organisation=org, code="2050").name, "Customer Deposits")
        self.assertEqual(Account.objects.get(organisation=org, code="2400").name, "WHT Payable")

    def test_codes_are_unique_per_org(self):
        org, _ = make_org("uniq")
        codes = list(Account.objects.filter(organisation=org).values_list("code", flat=True))
        self.assertEqual(len(codes), len(set(codes)))

    def test_accessors_return_the_mapped_account(self):
        org, _ = make_org("acc")
        for role, fn in ACCESSORS.items():
            self.assertEqual(fn(org).code, EXPECTED[role][0], role)


class MissingMapping(TestCase):
    def test_accessor_raises_with_the_role_named(self):
        org, _ = make_org("miss")
        mapping = AccountMapping.objects.get(organisation=org)
        for role, fn in ACCESSORS.items():
            if role == "shipping_income_account":
                continue  # has its own test below (falls back to the 4090 account)
            setattr(mapping, role, None)
            mapping.save()
            with self.assertRaises(GLAccountNotConfigured) as ctx:
                fn(org)
            self.assertEqual(ctx.exception.role, role)
            self.assertIn(role, str(ctx.exception))

    def test_delivery_accessor_raises_when_nothing_is_mapped_and_no_account_exists(self):
        org, _ = make_org("miss_del")
        Account.objects.filter(organisation=org, code="4090").delete()
        with self.assertRaises(GLAccountNotConfigured) as ctx:
            fa.delivery_income_account(org)
        self.assertEqual(ctx.exception.role, "shipping_income_account")


class DeliveryIncomeMappingBackfill(TestCase):
    """Migration accounting/0028: organisations whose delivery role is still empty get Delivery Income mapped
    (0026 had created the account and left the role empty); a mapping an organisation chose itself stays."""

    @staticmethod
    def run_migration():
        import importlib
        mod = importlib.import_module("apps.accounting.migrations.0028_map_delivery_income")
        mod.backfill(None, None)

    def test_an_organisation_with_the_role_empty_is_mapped_without_a_new_account(self):
        org, _ = make_org("m28a")
        AccountMapping.objects.filter(organisation=org).update(shipping_income_account=None)   # as 0026 left it
        before = Account.objects.filter(organisation=org).count()
        self.run_migration()
        mapping = AccountMapping.objects.get(organisation=org)
        self.assertEqual(mapping.shipping_income_account.code, "4090")
        self.assertEqual(Account.objects.filter(organisation=org).count(), before)

    def test_a_custom_mapping_is_not_overwritten(self):
        org, _ = make_org("m28b")
        own = Account.objects.create(
            organisation=org, code="4500", name="Courier Revenue",
            account_type=AccountType.REVENUE, account_group="Income", normal_balance="credit")
        AccountMapping.objects.filter(organisation=org).update(shipping_income_account=own)
        self.run_migration()
        self.assertEqual(AccountMapping.objects.get(organisation=org).shipping_income_account_id, own.id)

    def test_it_adopts_the_organisations_own_delivery_account_and_is_idempotent(self):
        org, _ = make_org("m28c")
        strip_to_old_chart(org)
        mine = Account.objects.create(
            organisation=org, code="4300", name="Delivery Charges Income",
            account_type=AccountType.REVENUE, account_group="Income", normal_balance="credit")
        self.run_migration()
        self.run_migration()
        self.assertEqual(AccountMapping.objects.get(organisation=org).shipping_income_account_id, mine.id)
        self.assertFalse(Account.objects.filter(organisation=org, code="4090").exists())


class Backfill(TestCase):
    def test_existing_org_is_backfilled(self):
        org, _ = make_org("old")
        strip_to_old_chart(org)
        report = fa.ensure_foundation_accounts(org)
        mapping = AccountMapping.objects.get(organisation=org)
        for role, (code, _t) in EXPECTED.items():
            self.assertEqual(getattr(mapping, role).code, code, role)
        created = {code for _r, code in report["created"]}
        self.assertEqual(created, {"1470", "2060", "2070", "1010", "1020", "6510", "4090", "6900", "2150"})

    def test_running_twice_changes_nothing(self):
        org, _ = make_org("twice")
        strip_to_old_chart(org)
        fa.ensure_foundation_accounts(org)
        snapshot = sorted(Account.objects.filter(organisation=org).values_list("code", "name", "id"))
        map_snapshot = AccountMapping.objects.filter(organisation=org).values().get()
        again = fa.ensure_foundation_accounts(org)
        self.assertEqual(again["created"], [])
        self.assertEqual(again["mapped"], [])
        self.assertEqual(sorted(Account.objects.filter(organisation=org).values_list("code", "name", "id")), snapshot)
        self.assertEqual(AccountMapping.objects.filter(organisation=org).values().get(), map_snapshot)
        self.assertEqual(AccountMapping.objects.filter(organisation=org).count(), 1)

    def test_custom_mapping_is_not_overwritten(self):
        org, _ = make_org("custom")
        own = Account.objects.create(
            organisation=org, code="1999", name="My Own Refund Liability",
            account_type=AccountType.LIABILITY, account_group="Liabilities", normal_balance="credit")
        own_ship = Account.objects.create(
            organisation=org, code="4500", name="Courier Revenue",
            account_type=AccountType.REVENUE, account_group="Income", normal_balance="credit")
        mapping = AccountMapping.objects.get(organisation=org)
        mapping.customer_refunds_payable_account = own
        mapping.shipping_income_account = own_ship
        mapping.wht_account = None
        mapping.save()
        fa.ensure_foundation_accounts(org)
        mapping.refresh_from_db()
        self.assertEqual(mapping.customer_refunds_payable_account_id, own.id)
        self.assertEqual(mapping.shipping_income_account_id, own_ship.id)
        self.assertEqual(mapping.wht_account.code, "2400")  # was empty, so filled

    def test_taken_code_moves_to_next_free_code_and_nothing_is_renamed(self):
        org, _ = make_org("taken")
        strip_to_old_chart(org)
        Account.objects.create(organisation=org, code="2060", name="Staff Loans Payable",
                               account_type=AccountType.LIABILITY, account_group="Liabilities",
                               normal_balance="credit")
        fa.ensure_foundation_accounts(org)
        self.assertEqual(Account.objects.get(organisation=org, code="2060").name, "Staff Loans Payable")
        self.assertEqual(fa.customer_refunds_payable_account(org).code, "2061")
        self.assertEqual(fa.customer_refunds_payable_account(org).name, "Customer Refunds Payable")
        # and a second run adopts it by name instead of making 2062
        fa.ensure_foundation_accounts(org)
        self.assertEqual(Account.objects.filter(organisation=org, name="Customer Refunds Payable").count(), 1)

    def test_existing_account_for_same_purpose_is_adopted_not_duplicated(self):
        org, _ = make_org("adopt")
        strip_to_old_chart(org)
        mine = Account.objects.create(
            organisation=org, code="4300", name="Delivery Charges Income",
            account_type=AccountType.REVENUE, account_group="Income", normal_balance="credit")
        fa.ensure_foundation_accounts(org)
        self.assertEqual(fa.delivery_income_account(org).id, mine.id)
        self.assertFalse(Account.objects.filter(organisation=org, code="4090").exists())

    def test_org_without_a_mapping_row_gets_one(self):
        org, _ = make_org("nomap")
        AccountMapping.objects.filter(organisation=org).delete()
        fa.ensure_foundation_accounts(org)
        self.assertEqual(AccountMapping.objects.filter(organisation=org).count(), 1)
        self.assertEqual(fa.wht_receivable_account(org).code, "1470")

    def test_other_organisation_is_untouched(self):
        a, _ = make_org("iso_a")
        b, _ = make_org("iso_b")
        strip_to_old_chart(a)
        strip_to_old_chart(b)
        before = sorted(Account.objects.filter(organisation=b).values_list("code", "id"))
        before_map = AccountMapping.objects.filter(organisation=b).values().get()
        fa.ensure_foundation_accounts(a)
        self.assertEqual(sorted(Account.objects.filter(organisation=b).values_list("code", "id")), before)
        self.assertEqual(AccountMapping.objects.filter(organisation=b).values().get(), before_map)
        # and org A's mapping never points at an account of org B
        mapping = AccountMapping.objects.get(organisation=a)
        for role in EXPECTED:
            if getattr(mapping, role) is not None:
                self.assertEqual(getattr(mapping, role).organisation_id, a.id)

    def test_command_dry_run_writes_nothing_and_apply_does(self):
        a, _ = make_org("cmd_a")
        b, _ = make_org("cmd_b")
        strip_to_old_chart(a)
        strip_to_old_chart(b)
        out = StringIO()
        call_command("ensure_foundation_accounts", stdout=out)
        self.assertIn("DRY RUN", out.getvalue())
        self.assertFalse(Account.objects.filter(organisation=a, code="2060").exists())
        call_command("ensure_foundation_accounts", "--apply", stdout=StringIO())
        self.assertTrue(Account.objects.filter(organisation=a, code="2060").exists())
        self.assertTrue(Account.objects.filter(organisation=b, code="2060").exists())
        # one organisation only
        strip_to_old_chart(a)
        strip_to_old_chart(b)
        call_command("ensure_foundation_accounts", "--apply", "--org", str(a.id), stdout=StringIO())
        self.assertTrue(Account.objects.filter(organisation=a, code="2060").exists())
        self.assertFalse(Account.objects.filter(organisation=b, code="2060").exists())

    def test_data_migration_function_is_idempotent_and_harmless(self):
        org, _ = make_org("mig")
        strip_to_old_chart(org)
        mod = importlib.import_module("apps.accounting.migrations.0026_backfill_foundation_accounts")
        mod.backfill(None, None)
        self.assertEqual(fa.customer_refunds_payable_account(org).code, "2060")
        snapshot = sorted(Account.objects.filter(organisation=org).values_list("code", "id"))
        mod.backfill(None, None)
        self.assertEqual(sorted(Account.objects.filter(organisation=org).values_list("code", "id")), snapshot)
        mod.noop(None, None)  # reverse does nothing


class OldCodeKeepsWorking(TestCase):
    """Rolling deploy: old code reads the mapping and posts as before, with the
    new accounts and roles present."""

    def test_old_roles_still_resolve_and_a_journal_posts(self):
        org, user = make_org("roll")
        cash = AccountMappingService.resolve(org, "cash_account")
        rev = AccountMappingService.resolve(org, "revenue_account")
        self.assertEqual(cash.code, "1001")
        self.assertEqual(rev.code, "4001")
        entry = AccountingService.post_journal_entry(
            org, "Cash sale", date(2026, 11, 1), [(cash, D("100"), D("0")), (rev, D("0"), D("100"))], user)
        self.assertEqual(entry.status, "posted")


class ReportClassification(TestCase):
    def setUp(self):
        self.org, self.user = make_org("rep")
        self.cash = AccountMappingService.resolve(self.org, "cash_account")
        self.rev = AccountMappingService.resolve(self.org, "revenue_account")

    def _post(self, ref, lines, source="manual"):
        return AccountingService.post_journal_entry(
            self.org, ref, date(2026, 11, 10), lines, self.user, source_type=source, source_ref=ref)

    def test_balance_sheet_puts_new_accounts_on_the_right_side(self):
        self._post("bs1", [(self.cash, D("1000"), D("0")), (fa.customer_refunds_payable_account(self.org), D("0"), D("400")),
                           (fa.grni_account(self.org), D("0"), D("100")),
                           (fa.income_tax_payable_account(self.org), D("0"), D("200")),
                           (fa.opening_balance_equity_account(self.org), D("0"), D("300"))])
        self._post("bs2", [(fa.wht_receivable_account(self.org), D("50"), D("0")),
                           (fa.undeposited_funds_account(self.org), D("70"), D("0")),
                           (fa.gateway_clearing_account(self.org), D("80"), D("0")),
                           (self.cash, D("0"), D("200"))])
        bs = AccountingService.balance_sheet(self.org)
        assets = {r["code"]: r["balance"] for r in bs["assets"]}
        liabs = {r["code"]: r["balance"] for r in bs["liabilities"]}
        equity = {r["code"]: r["balance"] for r in bs["equity"]}
        self.assertEqual(assets["1470"], D("50"))
        self.assertEqual(assets["1010"], D("70"))
        self.assertEqual(assets["1020"], D("80"))
        self.assertEqual(liabs["2060"], D("400"))
        self.assertEqual(liabs["2070"], D("100"))
        self.assertEqual(liabs["2150"], D("200"))
        self.assertEqual(equity["3900"], D("300"))
        self.assertTrue(bs["balanced"])
        self.assertEqual(bs["total_assets"], D("1000") - D("200") + D("200"))

    def test_gateway_fees_are_an_operating_expense_and_delivery_income_is_sales(self):
        self._post("pl1", [(self.cash, D("1000"), D("0")), (fa.delivery_income_account(self.org), D("0"), D("100")),
                           (self.rev, D("0"), D("900"))], source="sale")
        self._post("pl2", [(fa.gateway_fees_account(self.org), D("30"), D("0")), (self.cash, D("0"), D("30"))])
        pnl = ReportService.profit_and_loss(self.org, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(pnl["revenue"]["gross_sales"], D("1000"))        # 900 sales + 100 delivery
        self.assertEqual(pnl["operating_expenses"], D("30"))
        self.assertEqual(pnl["casualty_and_other_losses"], D("0"))
        self.assertEqual(pnl["net_profit"], D("970"))
        self.assertEqual(pnl["ledger_reconciliation"]["difference"], D("0"))

    def test_casualty_loss_is_its_own_line_outside_cost_of_sales_and_operating_expenses(self):
        inv = AccountMappingService.resolve(self.org, "inventory_account")
        self._post("c1", [(self.cash, D("2000"), D("0")), (self.rev, D("0"), D("2000"))], source="sale")
        self._post("c2", [(fa.casualty_loss_account(self.org), D("500"), D("0")), (inv, D("0"), D("500"))],
                   source="stock_adjustment")
        self._post("c3", [(fa.gateway_fees_account(self.org), D("40"), D("0")), (self.cash, D("0"), D("40"))])
        pnl = ReportService.profit_and_loss(self.org, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(pnl["casualty_and_other_losses"], D("500"))
        self.assertEqual(pnl["cost_of_goods_sold"], D("0"))                          # not in cost of sales
        self.assertEqual(pnl["cost_of_sales_breakdown"]["inventory_shrinkage_and_adjustments"], D("0"))
        self.assertEqual(pnl["operating_expenses"], D("40"))                         # not in operating expenses
        self.assertEqual(pnl["gross_profit"], D("2000"))
        self.assertEqual(pnl["net_profit"], D("1460"))                               # 2000 - 40 - 500
        self.assertEqual(pnl["ledger_reconciliation"]["difference"], D("0"))

    def test_balance_sheet_current_year_earnings_includes_casualty_loss(self):
        self._post("e1", [(self.cash, D("2000"), D("0")), (self.rev, D("0"), D("2000"))])
        inv = AccountMappingService.resolve(self.org, "inventory_account")
        self._post("e2", [(fa.casualty_loss_account(self.org), D("500"), D("0")), (inv, D("0"), D("500"))])
        bs = AccountingService.balance_sheet(self.org)
        self.assertEqual(bs["current_year_earnings"], D("1500"))
        self.assertTrue(bs["balanced"])
