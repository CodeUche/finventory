"""
Tax audit 2026-12-11: monthly reliefs must not be taken again in a run that pays no salary.

Nigeria Tax Act 2025 s.30: rent relief is 20% of annual rent paid, capped at NGN 500,000 a YEAR.
Life assurance premiums and voluntary pension contributions are relieved as actually paid. The
payroll engine spreads these monthly (1/12 of the rent relief, the monthly premium, the monthly
top-up). A 13th-month run pays no salary (its salary components are zeroed), so taking them again
there gave 13/12 of the annual rent relief and a 13th month of the other two, and took a second
voluntary pension deduction out of the employee's pay.
"""
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.payroll.services import PayrollService

ZERO_COMPONENTS = {
    'basic_salary': Decimal('0'), 'housing_allowance': Decimal('0'),
    'transport_allowance': Decimal('0'), 'leave_allowance': Decimal('0'),
    'other_allowances': Decimal('0'),
}
FULL_COMPONENTS = {
    'basic_salary': Decimal('400000'), 'housing_allowance': Decimal('70000'),
    'transport_allowance': Decimal('30000'), 'leave_allowance': Decimal('0'),
    'other_allowances': Decimal('0'),
}


def _employee():
    # NGN 3,000,000 annual rent -> 20% = 600,000, capped at 500,000 a year.
    return SimpleNamespace(annual_rent=Decimal('3000000'))


def _profile():
    return SimpleNamespace(
        voluntary_pension=Decimal('50000'), life_assurance_premium=Decimal('20000'),
        nhf_enrolled=False, paye_exempt=False,
    )


class ThirteenthMonthReliefTests(SimpleTestCase):

    def test_thirteenth_month_run_takes_no_monthly_reliefs(self):
        # 13th-month run: salary components zeroed, payout of 300,000 in extra_gross.
        calc = PayrollService.calculate_employee_paye(
            _employee(), extra_gross=Decimal('300000'), tax_profile=_profile(),
            components=dict(ZERO_COMPONENTS), proration_factor=Decimal('0'),
            ytd_taxable_prior=Decimal('0'), ytd_paye_withheld_prior=Decimal('0'),
        )
        # Before the fix: taxable 188,333.33 (300,000 - 50,000 - 20,000 - 41,666.67) and a
        # second 50,000 voluntary pension taken from pay.
        self.assertEqual(calc['taxable_income'], Decimal('300000'))
        self.assertEqual(calc['employee_pension'], Decimal('0'))
        self.assertEqual(calc['rent_relief'], Decimal('0'))
        self.assertEqual(calc['net_salary'], Decimal('300000') - calc['paye_tax'])

    def test_regular_month_still_takes_all_monthly_reliefs(self):
        calc = PayrollService.calculate_employee_paye(
            _employee(), tax_profile=_profile(), components=dict(FULL_COMPONENTS),
        )
        # Pension 8% of 500,000 = 40,000, plus 50,000 voluntary = 90,000.
        self.assertEqual(calc['employee_pension'], Decimal('90000'))
        self.assertEqual(calc['rent_relief'], Decimal('500000') / 12)
        # 500,000 - 90,000 - 41,666.67 - 20,000 = 348,333.33
        self.assertEqual(
            calc['taxable_income'].quantize(Decimal('0.01')), Decimal('348333.33'),
        )

    def test_twelve_regular_plus_thirteenth_never_exceeds_annual_rent_cap(self):
        regular = PayrollService.calculate_employee_paye(
            _employee(), tax_profile=_profile(), components=dict(FULL_COMPONENTS),
        )
        thirteenth = PayrollService.calculate_employee_paye(
            _employee(), extra_gross=Decimal('400000'), tax_profile=_profile(),
            components=dict(ZERO_COMPONENTS), proration_factor=Decimal('0'),
            ytd_taxable_prior=Decimal('0'), ytd_paye_withheld_prior=Decimal('0'),
        )
        total = (regular['rent_relief'] * 12 + thirteenth['rent_relief']).quantize(Decimal('0.01'))
        self.assertEqual(total, Decimal('500000.00'))
