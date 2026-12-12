"""
Tax audit 2026-12-11: calculation fixes checked against the law in force on that date.

Sources (PwC Worldwide Tax Summaries, Nigeria, last reviewed 29 May 2026):
  * PIT bands (Nigeria Tax Act 2025, Fourth Schedule): first 800,000 at 0%, next 2.2m at 15%,
    next 9m at 18%, next 13m at 21%, next 25m at 23%, above 50m at 25%. No CRA.
  * CIT: 30%, 0% for a small company (turnover up to 100m and fixed assets up to 250m),
    4% development levy for non-small companies. No 0.5%-of-turnover minimum tax; only a 15%
    minimum effective tax rate for NGN 50bn+ turnover or large multinational groups.
  * WHT (Deduction of Tax at Source (Withholding) Regulations 2024), resident rates:
    royalty 10% company / 5% individual; rent, hire and lease 10%; goods 2%; other services 2%;
    directors' fees 15% (individuals).
"""
import datetime
from decimal import Decimal

from django.test import TestCase

from apps.authentication.models import User
from apps.tax.models import TaxBracket, TaxConfig, WHTRate
from apps.tax.services import TaxService
from apps.tenancy.services import OrganisationService


def _org(email, name):
    user = User.objects.create_user(
        email=email, password="TestPass123!", first_name="Tax", last_name="Audit", is_verified=True,
    )
    return OrganisationService.create_organisation(
        name=name, owner=user, extra={"currency": "NGN", "country": "NG"},
    )


class CorporateMinimumTaxTests(TestCase):
    """The 0.5% turnover minimum tax is old law (CITA). It must not apply from tax year 2026."""

    def setUp(self):
        self.org = _org("cit_min_1211@example.com", "CIT Min Org")
        TaxConfig.objects.filter(organisation=self.org).delete()
        for year in (2025, 2026):
            TaxConfig.objects.create(
                organisation=self.org, name=f"NG CIT {year}", tax_type="corporate",
                country="NG", tax_year=year, is_progressive=False, flat_rate=Decimal("30"),
            )

    def test_no_turnover_minimum_tax_in_2026(self):
        # Non-small company (turnover 200m, assets 300m) with a tax loss of zero profit.
        # Old code charged 200m x 0.5% = 1,000,000. Under the NTA 2025 the CIT is 0.
        res = TaxService.calculate_income_tax(
            self.org, Decimal("0"), tax_year=2026, tax_type="corporate",
            gross_turnover=Decimal("200000000"), fixed_assets=Decimal("300000000"),
        )
        self.assertEqual(res["tax_payable"], Decimal("0.00"))
        self.assertFalse(res["minimum_tax_applied"])
        self.assertEqual(res["total_tax"], Decimal("0.00"))

    def test_low_profit_company_2026_pays_30_percent_plus_levy_only(self):
        # Profit 1,000,000 on turnover 400m. CIT 300,000 + levy 40,000 = 340,000.
        # Old code lifted CIT to the 2,000,000 turnover floor.
        res = TaxService.calculate_income_tax(
            self.org, Decimal("1000000"), tax_year=2026, tax_type="corporate",
            gross_turnover=Decimal("400000000"), fixed_assets=Decimal("300000000"),
        )
        self.assertEqual(res["tax_payable"], Decimal("300000.00"))
        self.assertEqual(res["development_levy"], Decimal("40000.00"))
        self.assertEqual(res["total_tax"], Decimal("340000.00"))

    def test_minimum_tax_still_applies_to_2025(self):
        # Tax year 2025 is still under the old law: 200m x 0.5% = 1,000,000.
        res = TaxService.calculate_income_tax(
            self.org, Decimal("0"), tax_year=2025, tax_type="corporate",
            gross_turnover=Decimal("200000000"), fixed_assets=Decimal("300000000"),
        )
        self.assertTrue(res["minimum_tax_applied"])
        self.assertEqual(res["tax_payable"], Decimal("1000000.000"))


class ConfigRollForwardTests(TestCase):
    """A new calendar year clones last year's config. The clone used to crash (TypeError)."""

    def setUp(self):
        self.org = _org("rollfwd_1211@example.com", "Roll Forward Org")
        self.seed_year = datetime.date.today().year

    def test_corporate_config_rolls_forward_and_stays_flat(self):
        next_year = self.seed_year + 1
        self.assertFalse(TaxConfig.objects.filter(organisation=self.org, tax_year=next_year).exists())
        res = TaxService.calculate_income_tax(
            self.org, Decimal("10000000"), tax_year=next_year, tax_type="corporate",
            gross_turnover=Decimal("200000000"), fixed_assets=Decimal("300000000"),
        )
        # Flat 30% on 10m = 3,000,000, plus 4% levy = 400,000.
        self.assertEqual(res["tax_payable"], Decimal("3000000.00"))
        self.assertEqual(res["development_levy"], Decimal("400000.00"))
        clone = TaxConfig.objects.get(organisation=self.org, tax_type="corporate", tax_year=next_year)
        self.assertFalse(clone.is_progressive)
        self.assertEqual(clone.country, "NG")

    def test_income_config_rolls_forward_with_all_brackets(self):
        next_year = self.seed_year + 1
        TaxService.calculate_income_tax(
            self.org, Decimal("5000000"), tax_year=next_year, tax_type="income",
        )
        prior = TaxConfig.objects.get(organisation=self.org, tax_type="income", tax_year=self.seed_year)
        clone = TaxConfig.objects.get(organisation=self.org, tax_type="income", tax_year=next_year)
        self.assertEqual(
            list(TaxBracket.objects.filter(config=clone).values_list(
                "lower_bound", "upper_bound", "rate", "cumulative_tax_below").order_by("lower_bound")),
            list(TaxBracket.objects.filter(config=prior).values_list(
                "lower_bound", "upper_bound", "rate", "cumulative_tax_below").order_by("lower_bound")),
        )


class NigeriaIncomePresetTests(TestCase):
    """New NG organisations must get the NTA 2025 bands, not the repealed PITA table."""

    def setUp(self):
        self.org = _org("pit_preset_1211@example.com", "PIT Preset Org")
        self.year = datetime.date.today().year

    def test_preset_brackets_are_nta_2025(self):
        cfg = TaxConfig.objects.get(organisation=self.org, tax_type="income", tax_year=self.year)
        self.assertEqual(cfg.personal_allowance, Decimal("0"))
        rows = list(cfg.brackets.order_by("lower_bound").values_list("lower_bound", "upper_bound", "rate"))
        self.assertEqual(rows, [
            (Decimal("0"), Decimal("800000"), Decimal("0")),
            (Decimal("800000"), Decimal("3000000"), Decimal("15")),
            (Decimal("3000000"), Decimal("12000000"), Decimal("18")),
            (Decimal("12000000"), Decimal("25000000"), Decimal("21")),
            (Decimal("25000000"), Decimal("50000000"), Decimal("23")),
            (Decimal("50000000"), None, Decimal("25")),
        ])

    def test_preset_cumulative_tax_matches_bands(self):
        cfg = TaxConfig.objects.get(organisation=self.org, tax_type="income", tax_year=self.year)
        running = Decimal("0")
        for b in cfg.brackets.order_by("lower_bound"):
            self.assertEqual(Decimal(str(b.cumulative_tax_below)), running, b)
            if b.upper_bound is not None:
                running += (Decimal(str(b.upper_bound)) - Decimal(str(b.lower_bound))) * Decimal(str(b.rate)) / 100

    def test_five_million_income(self):
        # 800k at 0 + 2.2m at 15% (330,000) + 2m at 18% (360,000) = 690,000.
        # The old PITA preset gave 944,000 (200k allowance, then 7/11/15/19/21/24% bands).
        res = TaxService.calculate_income_tax(
            self.org, Decimal("5000000"), tax_year=self.year, tax_type="income",
        )
        self.assertEqual(res["tax_payable"], Decimal("690000.00"))

    def test_seven_hundred_thousand_is_tax_free(self):
        res = TaxService.calculate_income_tax(
            self.org, Decimal("700000"), tax_year=self.year, tax_type="income",
        )
        self.assertEqual(res["tax_payable"], Decimal("0.00"))


class LegacyWHTSeedRatesTests(TestCase):
    """The WHT rate table seeded for new NG organisations must match the 2024 Regulations."""

    def setUp(self):
        self.org = _org("wht_seed_1211@example.com", "WHT Seed Org")

    def _rate(self, name):
        return WHTRate.objects.get(organisation=self.org, transaction_type=name)

    def test_royalty_individual_is_5(self):
        r = self._rate("Royalties")
        self.assertEqual((r.company_rate, r.individual_rate), (Decimal("10"), Decimal("5")))

    def test_directors_fees_are_15(self):
        self.assertEqual(self._rate("Director Fees").individual_rate, Decimal("15"))

    def test_hire_of_equipment_is_rent_hire_lease_10(self):
        r = self._rate("Hire of Equipment / Vehicles")
        self.assertEqual((r.company_rate, r.individual_rate), (Decimal("10"), Decimal("10")))

    def test_goods_and_services_individual_resident_is_2(self):
        self.assertEqual(self._rate("Supply of Goods (>₦2m/month)").individual_rate, Decimal("2"))
        self.assertEqual(self._rate("Supply of Services (>₦2m/month)").individual_rate, Decimal("2"))
