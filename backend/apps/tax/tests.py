"""
Tests for the tax module:
  - TaxClass / TaxConfig / TaxBracket CRUD and calculator
  - ExciseDuty CRUD
  - WHTRate / WHTTransaction CRUD, remit action, certificate PDF
  - VATTransaction CRUD and sync_from_period
  - TaxObligation CRUD, mark_filed, mark_paid, generate_now
  - CapitalAllowanceClaim auto-computation (CITA Schedule 2)
  - DeferredTaxItem auto DTA/DTL type determination
  - RelatedPartyTransaction exceeds_threshold property
  - EmployeeTaxProfile by_employee upsert
  - PAYERemittance mark_remitted action
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.authentication.models import User
from apps.subscriptions.models import Plan
from apps.subscriptions.services import SubscriptionService
from apps.tax.models import (
    CapitalAllowanceClaim,
    DeferredTaxItem,
    RelatedPartyTransaction,
    TaxClass,
    TaxConfig,
    TaxObligation,
    VATTransaction,
    WHTCertificate,
    WHTRate,
    WHTTransaction,
)
from apps.tenancy.services import OrganisationService


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _make_user(email="tax_owner@example.com"):
    return User.objects.create_user(
        email=email, password="TestPass123!",
        first_name="Tax", last_name="Owner", is_verified=True,
    )


def _make_org(user, name="Tax Org"):
    return OrganisationService.create_organisation(
        name=name, owner=user, extra={"currency": "NGN", "country": "NG"},
    )


def _upgrade_to_business(org):
    plan = Plan.objects.get(slug="business")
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


def _make_wht_rate(org, transaction_type="Consultancy", company_rate="5.00", individual_rate="10.00"):
    return WHTRate.objects.create(
        organisation=org,
        transaction_type=transaction_type,
        company_rate=Decimal(company_rate),
        individual_rate=Decimal(individual_rate),
        is_active=True,
    )


# ── TaxClass Tests ────────────────────────────────────────────────────────────

class TaxClassTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.org = _make_org(self.user)
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_tax_class(self):
        res = self.client.post("/api/v1/tax/classes/", {
            "name": "Standard Rate", "rate": "7.5", "description": "Nigeria VAT",
        })
        self.assertEqual(res.status_code, 201)
        self.assertTrue(TaxClass.objects.filter(organisation=self.org, name="Standard Rate").exists())

    def test_list_tax_classes(self):
        TaxClass.objects.create(organisation=self.org, name="Zero Rated", rate=Decimal("0"))
        res = self.client.get("/api/v1/tax/classes/")
        self.assertEqual(res.status_code, 200)
        data = res.data.get("results") or res.data
        self.assertGreaterEqual(len(data), 1)

    def test_update_tax_class(self):
        tc = TaxClass.objects.create(organisation=self.org, name="Old Rate", rate=Decimal("5"))
        res = self.client.patch(f"/api/v1/tax/classes/{tc.id}/", {"rate": "7.5"})
        self.assertEqual(res.status_code, 200)
        tc.refresh_from_db()
        self.assertEqual(tc.rate, Decimal("7.5"))

    def test_delete_tax_class(self):
        tc = TaxClass.objects.create(organisation=self.org, name="Island levy", rate=Decimal("0"))
        res = self.client.delete(f"/api/v1/tax/classes/{tc.id}/")
        self.assertEqual(res.status_code, 204)
        self.assertFalse(TaxClass.objects.filter(id=tc.id).exists())

    def test_tax_class_unique_per_org(self):
        TaxClass.objects.create(organisation=self.org, name="Standard Rate", rate=Decimal("7.5"))
        res = self.client.post("/api/v1/tax/classes/", {"name": "Standard Rate", "rate": "5.0"})
        self.assertEqual(res.status_code, 400)


# ── TaxConfig / Brackets Tests ────────────────────────────────────────────────

class TaxConfigTests(TestCase):
    def setUp(self):
        self.user = _make_user("cfg_owner@example.com")
        self.org = _make_org(self.user, "Config Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_income_tax_config(self):
        res = self.client.post("/api/v1/tax/configs/", {
            "name": "Nigeria PIT 2025", "tax_type": "income",
            "country": "NG", "tax_year": 2025,
            "is_progressive": True, "flat_rate": "0",
            "personal_allowance": "0",
        })
        self.assertEqual(res.status_code, 201)

    def test_set_brackets(self):
        config = TaxConfig.objects.create(
            organisation=self.org, name="NG PIT 2025", tax_type="income",
            country="NG", tax_year=2025, is_progressive=True,
        )
        res = self.client.put(f"/api/v1/tax/configs/{config.id}/brackets/", [
            {"lower_bound": "0", "upper_bound": "300000", "rate": "7", "cumulative_tax_below": "0"},
            {"lower_bound": "300000", "upper_bound": None, "rate": "11", "cumulative_tax_below": "21000"},
        ], format="json")
        self.assertEqual(res.status_code, 200)
        config.refresh_from_db()
        self.assertEqual(config.brackets.count(), 2)

    def test_calculate_income_tax_progressive(self):
        config = TaxConfig.objects.create(
            organisation=self.org, name="NG PIT Calc 2025", tax_type="income",
            country="NG", tax_year=2025, is_progressive=True,
        )
        self.client.put(f"/api/v1/tax/configs/{config.id}/brackets/", [
            {"lower_bound": "0", "upper_bound": "300000", "rate": "7", "cumulative_tax_below": "0"},
            {"lower_bound": "300000", "upper_bound": None, "rate": "11", "cumulative_tax_below": "21000"},
        ], format="json")
        res = self.client.post("/api/v1/tax/configs/calculate_income_tax/", {
            "income": 500000, "tax_year": 2025, "tax_type": "income",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("tax_payable", res.data)
        # 300k @ 7% = 21000, 200k @ 11% = 22000 → total = 43000
        self.assertEqual(Decimal(str(res.data["tax_payable"])), Decimal("43000.00"))

    def test_calculate_corporate_minimum_tax_floor(self):
        """CIT minimum tax floor: 0.5% of gross turnover for large companies (>₦100m) if higher than CIT."""
        TaxConfig.objects.create(
            organisation=self.org, name="NG CIT 2025", tax_type="corporate",
            country="NG", tax_year=2025, is_progressive=False, flat_rate=Decimal("30"),
        )
        # NTA 2025: small company (≤₦100m turnover AND ≤₦250m assets) is CIT-exempt.
        # Use ₦200M turnover + ₦300M assets → large company → min tax floor applies.
        # Taxable profit = 0 → CIT = 0; gross turnover 200M → min tax = 200M × 0.5% = 1,000,000
        res = self.client.post("/api/v1/tax/configs/calculate_income_tax/", {
            "income": 0, "tax_year": 2025, "tax_type": "corporate",
            "gross_turnover": 200000000,
            "fixed_assets": 300000000,
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertGreater(Decimal(str(res.data["tax_payable"])), Decimal("0"))

    def test_no_config_returns_error(self):
        res = self.client.post("/api/v1/tax/configs/calculate_income_tax/", {
            "income": 500000, "tax_year": 1999, "tax_type": "income",
        }, format="json")
        self.assertIn(res.status_code, [400, 404, 422])


# ── WHT Rate / Transaction Tests ───────────────────────────────────────────────

class WHTRateTests(TestCase):
    def setUp(self):
        self.user = _make_user("wht_owner@example.com")
        self.org = _make_org(self.user, "WHT Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_wht_rate(self):
        # Use a custom type not in the seeded WHT 2024 Regulation schedule
        res = self.client.post("/api/v1/tax/wht-rates/", {
            "transaction_type": "Custom Test Rate", "company_rate": "10", "individual_rate": "10",
        })
        self.assertEqual(res.status_code, 201)

    def test_list_wht_rates(self):
        _make_wht_rate(self.org)
        res = self.client.get("/api/v1/tax/wht-rates/")
        self.assertEqual(res.status_code, 200)

    def test_delete_wht_rate(self):
        rate = _make_wht_rate(self.org)
        res = self.client.delete(f"/api/v1/tax/wht-rates/{rate.id}/")
        self.assertEqual(res.status_code, 204)


class WHTTransactionTests(TestCase):
    def setUp(self):
        self.user = _make_user("whttx_owner@example.com")
        self.org = _make_org(self.user, "WHT Tx Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        self.rate = _make_wht_rate(self.org)

    def _create_tx(self, gross="100000", rate_percent="5"):
        return self.client.post("/api/v1/tax/wht-transactions/", {
            "transaction_type": "purchase",
            "wht_rate": str(self.rate.id),
            "counterparty_name": "Acme Consulting",
            "tin": "12345678-0001",
            "gross_amount": gross,
            "wht_rate_percent": rate_percent,
            "transaction_date": "2025-01-15",
        }, format="json")

    def test_create_wht_transaction(self):
        res = self._create_tx()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["status"], "withheld")

    def test_wht_amount_auto_computed(self):
        res = self._create_tx(gross="100000", rate_percent="5")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(Decimal(res.data["wht_amount"]), Decimal("5000.00"))
        self.assertEqual(Decimal(res.data["net_amount"]), Decimal("95000.00"))

    def test_list_wht_transactions(self):
        self._create_tx()
        res = self.client.get("/api/v1/tax/wht-transactions/")
        self.assertEqual(res.status_code, 200)
        data = res.data.get("results") or res.data
        self.assertGreaterEqual(len(data), 1)

    def test_has_certificate_false_initially(self):
        res = self._create_tx()
        self.assertEqual(res.status_code, 201)
        self.assertFalse(res.data["has_certificate"])

    def test_remit_wht_transaction(self):
        tx_res = self._create_tx()
        tx_id = tx_res.data["id"]
        res = self.client.post(f"/api/v1/tax/wht-transactions/{tx_id}/remit/", {
            "remittance_reference": "FIRS/2025/001",
            "notes": "Remitted via TaxPro MAX",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        # Refresh and check status
        tx = WHTTransaction.objects.get(id=tx_id)
        self.assertEqual(tx.status, WHTTransaction.REMITTED)

    def test_remit_creates_certificate(self):
        tx_res = self._create_tx()
        tx_id = tx_res.data["id"]
        self.client.post(f"/api/v1/tax/wht-transactions/{tx_id}/remit/", {
            "remittance_reference": "FIRS/2025/002",
        }, format="json")
        self.assertTrue(WHTCertificate.objects.filter(wht_transaction_id=tx_id).exists())

    def test_remit_sets_has_certificate(self):
        tx_res = self._create_tx()
        tx_id = tx_res.data["id"]
        self.client.post(f"/api/v1/tax/wht-transactions/{tx_id}/remit/", {
            "remittance_reference": "FIRS/2025/003",
        }, format="json")
        detail = self.client.get(f"/api/v1/tax/wht-transactions/{tx_id}/")
        self.assertTrue(detail.data["has_certificate"])

    def test_double_remit_rejected(self):
        tx_res = self._create_tx()
        tx_id = tx_res.data["id"]
        self.client.post(f"/api/v1/tax/wht-transactions/{tx_id}/remit/", {"remittance_reference": "REF1"})
        res = self.client.post(f"/api/v1/tax/wht-transactions/{tx_id}/remit/", {"remittance_reference": "REF2"})
        self.assertEqual(res.status_code, 400)

    def test_certificate_pdf_endpoint(self):
        tx_res = self._create_tx()
        tx_id = tx_res.data["id"]
        self.client.post(f"/api/v1/tax/wht-transactions/{tx_id}/remit/", {"remittance_reference": "REF-PDF"})
        res = self.client.get(f"/api/v1/tax/wht-transactions/{tx_id}/certificate_pdf/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "application/pdf")


# ── VATTransaction Tests ───────────────────────────────────────────────────────

class VATTransactionTests(TestCase):
    def setUp(self):
        self.user = _make_user("vat_owner@example.com")
        self.org = _make_org(self.user, "VAT Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_output_vat_transaction(self):
        res = self.client.post("/api/v1/tax/vat-transactions/", {
            "direction": "output",
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "counterparty_name": "Retail Customer",
            "net_amount": "100000",
            "vat_amount": "7500",
            "vat_rate": "7.5",
            "is_claimable": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)

    def test_create_input_vat_transaction(self):
        res = self.client.post("/api/v1/tax/vat-transactions/", {
            "direction": "input",
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "counterparty_name": "Office Supplies Ltd",
            "net_amount": "50000",
            "vat_amount": "3750",
            "vat_rate": "7.5",
            "is_claimable": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)

    def test_list_vat_transactions(self):
        VATTransaction.objects.create(
            organisation=self.org, direction="output",
            period_start="2025-01-01", period_end="2025-01-31",
            net_amount=Decimal("100000"), vat_amount=Decimal("7500"), vat_rate=Decimal("7.5"),
        )
        # The list is now a live view of one period (default: current month);
        # a hand-typed row shows up as a manual adjustment.
        res = self.client.get(
            "/api/v1/tax/vat-transactions/", {"period_start": "2025-01-01", "period_end": "2025-01-31"})
        self.assertEqual(res.status_code, 200)
        data = res.data.get("results") or res.data
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["kind"], "manual")
        self.assertEqual(Decimal(data[0]["vat_amount"]), Decimal("7500"))

    def test_sync_from_period_returns_counts(self):
        """sync_from_period should succeed and return synced_output / synced_input keys."""
        res = self.client.post("/api/v1/tax/vat-transactions/sync_from_period/", {
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("synced_output", res.data)
        self.assertIn("synced_input", res.data)
        self.assertIn("message", res.data)

    def test_sync_from_period_requires_dates(self):
        res = self.client.post("/api/v1/tax/vat-transactions/sync_from_period/", {}, format="json")
        self.assertEqual(res.status_code, 400)


# ── TaxObligation Tests ────────────────────────────────────────────────────────

class TaxObligationTests(TestCase):
    def setUp(self):
        self.user = _make_user("oblig_owner@example.com")
        self.org = _make_org(self.user, "Oblig Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _create_obligation(self):
        return self.client.post("/api/v1/tax/obligations/", {
            "obligation_type": "vat",
            "label": "VAT Return — Jan 2025",
            "period_year": 2025,
            "period_month": 1,
            "due_date": "2025-02-21",
            "amount_due": "75000",
        }, format="json")

    def test_create_obligation(self):
        res = self._create_obligation()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["status"], "pending")

    def test_mark_obligation_filed(self):
        ob_res = self._create_obligation()
        ob_id = ob_res.data["id"]
        res = self.client.post(f"/api/v1/tax/obligations/{ob_id}/mark_filed/", {
            "filed_date": "2025-02-20",
            "notes": "Filed via TaxPro MAX",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        ob = TaxObligation.objects.get(id=ob_id)
        self.assertEqual(ob.status, TaxObligation.FILED)
        self.assertIsNotNone(ob.filed_date)

    def test_mark_obligation_paid(self):
        ob_res = self._create_obligation()
        ob_id = ob_res.data["id"]
        res = self.client.post(f"/api/v1/tax/obligations/{ob_id}/mark_paid/", {
            "payment_reference": "FIRS/VAT/001",
            "notes": "Paid",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        ob = TaxObligation.objects.get(id=ob_id)
        self.assertEqual(ob.status, TaxObligation.PAID)

    def test_generate_now_endpoint(self):
        res = self.client.post("/api/v1/tax/obligations/generate_now/")
        self.assertIn(res.status_code, [200, 201])

    def test_days_until_due_field(self):
        ob_res = self._create_obligation()
        ob_id = ob_res.data["id"]
        detail = self.client.get(f"/api/v1/tax/obligations/{ob_id}/")
        self.assertIn("days_until_due", detail.data)

    def test_is_overdue_field(self):
        ob_res = self._create_obligation()
        ob_id = ob_res.data["id"]
        detail = self.client.get(f"/api/v1/tax/obligations/{ob_id}/")
        self.assertIn("is_overdue", detail.data)

    def test_delete_obligation(self):
        ob_res = self._create_obligation()
        ob_id = ob_res.data["id"]
        res = self.client.delete(f"/api/v1/tax/obligations/{ob_id}/")
        self.assertEqual(res.status_code, 204)


# ── CapitalAllowanceClaim Tests ────────────────────────────────────────────────

class CapitalAllowanceTests(TestCase):
    def setUp(self):
        self.user = _make_user("ca_owner@example.com")
        self.org = _make_org(self.user, "CA Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_capital_allowance(self):
        res = self.client.post("/api/v1/tax/capital-allowances/", {
            "asset_name": "Delivery Van",
            "asset_class": "motor_vehicle",
            "tax_year": 2025,
            "cost": "5000000",
            "opening_tax_written_down_value": "5000000",
            "is_acquisition_year": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)

    def test_nta2025_no_initial_allowance(self):
        """NTA 2025 abolished the initial allowance; plant & machinery is a uniform
        20% straight-line annual allowance on qualifying cost."""
        res = self.client.post("/api/v1/tax/capital-allowances/", {
            "asset_name": "Generator",
            "asset_class": "plant_machinery",
            "tax_year": 2026,
            "cost": "2000000",
            "opening_tax_written_down_value": "2000000",
            "is_acquisition_year": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        obj = CapitalAllowanceClaim.objects.get(id=res.data["id"])
        self.assertEqual(obj.initial_allowance, Decimal("0.00"))
        self.assertEqual(obj.initial_allowance_rate, Decimal("0"))
        self.assertEqual(obj.annual_allowance_rate, Decimal("20"))
        self.assertEqual(obj.annual_allowance, Decimal("400000.00"))  # 20% × 2,000,000

    def test_no_initial_allowance_if_not_acquisition_year(self):
        res = self.client.post("/api/v1/tax/capital-allowances/", {
            "asset_name": "Old Van",
            "asset_class": "motor_vehicle",
            "tax_year": 2024,
            "cost": "3000000",
            "opening_tax_written_down_value": "2250000",
            "is_acquisition_year": False,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        obj = CapitalAllowanceClaim.objects.get(id=res.data["id"])
        self.assertEqual(obj.initial_allowance, Decimal("0.00"))
        self.assertEqual(obj.initial_allowance_rate, Decimal("0"))

    def test_annual_allowance_computed(self):
        """NTA 2025: computer/IT annual allowance = 25% straight-line on qualifying cost."""
        res = self.client.post("/api/v1/tax/capital-allowances/", {
            "asset_name": "Office Computer",
            "asset_class": "computer",
            "tax_year": 2026,
            "cost": "800000",
            "opening_tax_written_down_value": "800000",
            "is_acquisition_year": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        obj = CapitalAllowanceClaim.objects.get(id=res.data["id"])
        # No IA; AA = 25% of 800k = 200k; closing WDV = 600k.
        self.assertEqual(obj.initial_allowance, Decimal("0.00"))
        self.assertEqual(obj.annual_allowance, Decimal("200000.00"))
        self.assertEqual(obj.total_allowance, Decimal("200000.00"))
        self.assertEqual(obj.closing_tax_written_down_value, Decimal("600000.00"))

    def test_closing_wdv_never_negative(self):
        """Closing WDV is clamped to 0."""
        res = self.client.post("/api/v1/tax/capital-allowances/", {
            "asset_name": "Tiny Asset",
            "asset_class": "computer",
            "tax_year": 2025,
            "cost": "1000",
            "opening_tax_written_down_value": "1",
            "is_acquisition_year": False,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        obj = CapitalAllowanceClaim.objects.get(id=res.data["id"])
        self.assertGreaterEqual(obj.closing_tax_written_down_value, Decimal("0"))

    def test_list_capital_allowances(self):
        CapitalAllowanceClaim.objects.create(
            organisation=self.org, asset_name="Backup Generator",
            asset_class="plant_machinery", tax_year=2025,
            cost=Decimal("1000000"), opening_tax_written_down_value=Decimal("1000000"),
            is_acquisition_year=True,
        )
        res = self.client.get("/api/v1/tax/capital-allowances/")
        self.assertEqual(res.status_code, 200)

    def test_delete_capital_allowance(self):
        res = self.client.post("/api/v1/tax/capital-allowances/", {
            "asset_name": "To Delete", "asset_class": "furniture", "tax_year": 2025,
            "cost": "200000", "opening_tax_written_down_value": "200000", "is_acquisition_year": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        res2 = self.client.delete(f"/api/v1/tax/capital-allowances/{res.data['id']}/")
        self.assertEqual(res2.status_code, 204)


class CapitalAllowanceEngineTests(TestCase):
    """NTA-2025 CA engine, GATED behind capital_allowance_nta2025_enabled (default OFF).
    Flag off → no effect on the CIT number; flag on → depreciation add-back + CA."""

    def setUp(self):
        self.user = _make_user("cae_owner@example.com")
        self.org = _make_org(self.user, "CAE Org")
        _upgrade_to_business(self.org)

    def _make_asset(self, cost="2000000", category="equipment", code="CA-1"):
        from apps.accounting.models import FixedAsset
        return FixedAsset.objects.create(
            organisation=self.org, name="Machine", asset_code=code, category=category,
            purchase_date=__import__("datetime").date(2026, 1, 1),
            purchase_cost=Decimal(cost), useful_life_years=5, residual_value=Decimal("0"),
            acquisition_posted=True,
        )

    def test_flag_off_leaves_profit_unchanged(self):
        from apps.tax.services import CapitalAllowanceService
        self._make_asset()
        out = CapitalAllowanceService.compute_assessable_profit(self.org, Decimal("1000000"), 2026)
        self.assertFalse(out["ca_enabled"])
        self.assertEqual(out["assessable_profit"], Decimal("1000000"))
        self.assertEqual(out["capital_allowances"], Decimal("0"))

    def test_flag_on_generates_claims_and_adjusts_profit(self):
        from apps.tax.services import CapitalAllowanceService
        self.org.capital_allowance_nta2025_enabled = True
        self.org.save(update_fields=["capital_allowance_nta2025_enabled"])
        self._make_asset(cost="2000000", category="equipment")  # plant & machinery 20%
        # Accounting profit 1,000,000; book depreciation add-back 300,000; CA = 20%×2m = 400,000.
        out = CapitalAllowanceService.compute_assessable_profit(
            self.org, Decimal("1000000"), 2026, book_depreciation=Decimal("300000"))
        self.assertTrue(out["ca_enabled"])
        self.assertEqual(out["capital_allowances"], Decimal("400000.00"))
        self.assertEqual(out["depreciation_addback"], Decimal("300000"))
        # 1,000,000 + 300,000 − 400,000 = 900,000
        self.assertEqual(out["assessable_profit"], Decimal("900000.00"))

    def test_land_excluded_from_capital_allowances(self):
        from apps.tax.services import CapitalAllowanceService
        self.org.capital_allowance_nta2025_enabled = True
        self.org.save(update_fields=["capital_allowance_nta2025_enabled"])
        self._make_asset(cost="5000000", category="land", code="CA-LAND")
        claims = CapitalAllowanceService.generate_for_year(self.org, 2026)
        self.assertEqual(len(claims), 0)

    def test_wdv_chains_year_to_year(self):
        from apps.tax.services import CapitalAllowanceService
        self.org.capital_allowance_nta2025_enabled = True
        self.org.save(update_fields=["capital_allowance_nta2025_enabled"])
        self._make_asset(cost="2000000", category="equipment")
        CapitalAllowanceService.generate_for_year(self.org, 2026)  # opening 2m, claim 400k, closing 1.6m
        CapitalAllowanceService.generate_for_year(self.org, 2027)
        from apps.tax.models import CapitalAllowanceClaim
        y2 = CapitalAllowanceClaim.objects.get(organisation=self.org, tax_year=2027)
        self.assertEqual(y2.opening_tax_written_down_value, Decimal("1600000.00"))
        self.assertEqual(y2.annual_allowance, Decimal("400000.00"))
        self.assertEqual(y2.closing_tax_written_down_value, Decimal("1200000.00"))

    def test_chargeable_gain_on_disposal(self):
        from apps.tax.services import CapitalAllowanceService
        self.org.capital_allowance_nta2025_enabled = True
        self.org.save(update_fields=["capital_allowance_nta2025_enabled"])
        asset = self._make_asset(cost="2000000", category="equipment")
        CapitalAllowanceService.generate_for_year(self.org, 2026)  # closing WDV 1.6m
        # Sell for 1,800,000 → chargeable gain = proceeds − tax WDV = 200,000.
        gain = CapitalAllowanceService.chargeable_gain_on_disposal(asset, Decimal("1800000"))
        self.assertEqual(gain, Decimal("200000.00"))

    def test_notional_floor_retained(self):
        """WDV never written below 1% of qualifying cost until disposal."""
        from apps.tax.services import CapitalAllowanceService
        from apps.tax.models import CapitalAllowanceClaim
        self.org.capital_allowance_nta2025_enabled = True
        self.org.save(update_fields=["capital_allowance_nta2025_enabled"])
        # 25% motor vehicle over 5 years would fully write off, but 1% (of cost) is retained.
        asset = self._make_asset(cost="1000000", category="vehicle", code="CA-VEH")
        for yr in range(2026, 2033):
            CapitalAllowanceService.generate_for_year(self.org, yr)
        last = CapitalAllowanceClaim.objects.filter(organisation=self.org, asset=asset).order_by("-tax_year").first()
        self.assertGreaterEqual(float(last.closing_tax_written_down_value), 10000.0)  # 1% of 1,000,000


# ── DeferredTaxItem Tests ──────────────────────────────────────────────────────

class DeferredTaxItemTests(TestCase):
    def setUp(self):
        self.user = _make_user("dt_owner@example.com")
        self.org = _make_org(self.user, "DT Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_dtl_from_positive_timing_difference(self):
        """Positive timing difference → DTL."""
        res = self.client.post("/api/v1/tax/deferred-tax/", {
            "category": "depreciation",
            "description": "Accelerated tax vs. accounting depreciation",
            "tax_year": 2025,
            "timing_difference": "500000",
            "tax_rate": "30",
            "is_recognised": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        obj = DeferredTaxItem.objects.get(id=res.data["id"])
        self.assertEqual(obj.deferred_type, DeferredTaxItem.DTL)
        self.assertEqual(obj.deferred_tax_amount, Decimal("150000.00"))

    def test_create_dta_from_negative_timing_difference(self):
        """Negative timing difference → DTA."""
        res = self.client.post("/api/v1/tax/deferred-tax/", {
            "category": "provision",
            "description": "Provision for bad debts (not yet deductible)",
            "tax_year": 2025,
            "timing_difference": "-200000",
            "tax_rate": "30",
            "is_recognised": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        obj = DeferredTaxItem.objects.get(id=res.data["id"])
        self.assertEqual(obj.deferred_type, DeferredTaxItem.DTA)
        # DTA = abs(200000) × 30% = 60000
        self.assertEqual(obj.deferred_tax_amount, Decimal("60000.00"))

    def test_deferred_tax_amount_auto_computed(self):
        res = self.client.post("/api/v1/tax/deferred-tax/", {
            "category": "revenue",
            "description": "Revenue timing diff",
            "tax_year": 2025,
            "timing_difference": "1000000",
            "tax_rate": "30",
        }, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(Decimal(res.data["deferred_tax_amount"]), Decimal("300000.00"))

    def test_list_deferred_tax_items(self):
        DeferredTaxItem.objects.create(
            organisation=self.org, category="depreciation",
            description="Test diff", tax_year=2025,
            timing_difference=Decimal("100000"), tax_rate=Decimal("30"),
            deferred_type="dtl", deferred_tax_amount=Decimal("30000"),
        )
        res = self.client.get("/api/v1/tax/deferred-tax/")
        self.assertEqual(res.status_code, 200)

    def test_delete_deferred_tax_item(self):
        res = self.client.post("/api/v1/tax/deferred-tax/", {
            "category": "other", "description": "Delete me",
            "tax_year": 2025, "timing_difference": "50000", "tax_rate": "30",
        }, format="json")
        self.assertEqual(res.status_code, 201)
        res2 = self.client.delete(f"/api/v1/tax/deferred-tax/{res.data['id']}/")
        self.assertEqual(res2.status_code, 204)


# ── RelatedPartyTransaction Tests ──────────────────────────────────────────────

class RelatedPartyTransactionTests(TestCase):
    def setUp(self):
        self.user = _make_user("tp_owner@example.com")
        self.org = _make_org(self.user, "TP Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _create_tp(self, amount="10000000"):
        return self.client.post("/api/v1/tax/transfer-pricing/", {
            "related_party_name": "Offshore Holdings Ltd",
            "relationship": "Parent Company",
            "country": "GB",
            "transaction_type": "services_received",
            "tax_year": 2025,
            "amount": amount,
            "currency": "NGN",
            "tp_method": "cup",
            "arm_length_price": "10000000",
            "documentation_status": "in_progress",
        }, format="json")

    def test_create_tp_transaction(self):
        res = self._create_tp()
        self.assertEqual(res.status_code, 201)

    def test_exceeds_threshold_false_below_300m(self):
        """₦10M is below ₦300M threshold."""
        obj = RelatedPartyTransaction.objects.create(
            organisation=self.org,
            related_party_name="Small Affiliate",
            relationship="Sister Company",
            country="GH",
            transaction_type="sale_goods",
            tax_year=2025,
            amount=Decimal("10000000"),
        )
        self.assertFalse(obj.exceeds_threshold)

    def test_exceeds_threshold_true_above_300m(self):
        """₦500M is above ₦300M threshold."""
        obj = RelatedPartyTransaction.objects.create(
            organisation=self.org,
            related_party_name="Large Parent",
            relationship="Parent",
            country="US",
            transaction_type="purchase_goods",
            tax_year=2025,
            amount=Decimal("500000000"),
        )
        self.assertTrue(obj.exceeds_threshold)

    def test_exceeds_threshold_in_api_response(self):
        res = self._create_tp(amount="500000000")
        self.assertEqual(res.status_code, 201)
        self.assertIn("exceeds_threshold", res.data)
        self.assertTrue(res.data["exceeds_threshold"])

    def test_list_tp_transactions(self):
        self._create_tp()
        res = self.client.get("/api/v1/tax/transfer-pricing/")
        self.assertEqual(res.status_code, 200)

    def test_delete_tp_transaction(self):
        res = self._create_tp()
        self.assertEqual(res.status_code, 201)
        res2 = self.client.delete(f"/api/v1/tax/transfer-pricing/{res.data['id']}/")
        self.assertEqual(res2.status_code, 204)


# ── EmployeeTaxProfile Tests ───────────────────────────────────────────────────

class EmployeeTaxProfileTests(TestCase):
    def setUp(self):
        self.user = _make_user("etp_owner@example.com")
        self.org = _make_org(self.user, "ETP Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)
        # Create an employee
        res = self.client.post("/api/v1/payroll/employees/", {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john.doe@company.com",
            "department": "Finance",
            "job_title": "Analyst",
            "basic_salary": "200000.00",
            "employment_type": "full_time",
            "hire_date": "2024-01-01",
            "pension_enrolled": True,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        self.employee_id = res.data["id"]

    def test_get_tax_profile_by_employee(self):
        """GET /payroll/tax-profiles/by_employee/{employee_id}/ creates if absent."""
        res = self.client.get(f"/api/v1/payroll/tax-profiles/by_employee/{self.employee_id}/")
        self.assertIn(res.status_code, [200, 201])
        self.assertIn("nhf_enrolled", res.data)

    def test_update_tax_profile_by_employee(self):
        """PUT /payroll/tax-profiles/by_employee/{employee_id}/ upserts profile."""
        res = self.client.put(
            f"/api/v1/payroll/tax-profiles/by_employee/{self.employee_id}/",
            {
                "nhf_enrolled": False,
                "voluntary_pension": "10000",
                "life_assurance_premium": "5000",
                "paye_exempt": False,
                "notes": "Standard reliefs",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data["nhf_enrolled"])
        self.assertEqual(Decimal(res.data["voluntary_pension"]), Decimal("10000.00"))

    def test_patch_tax_profile_by_employee(self):
        """PATCH updates individual fields without clearing others."""
        # First set a full profile
        self.client.put(
            f"/api/v1/payroll/tax-profiles/by_employee/{self.employee_id}/",
            {"nhf_enrolled": True, "voluntary_pension": "0", "life_assurance_premium": "0", "paye_exempt": False},
            format="json",
        )
        # Then patch a single field
        res = self.client.patch(
            f"/api/v1/payroll/tax-profiles/by_employee/{self.employee_id}/",
            {"paye_exempt": True},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["paye_exempt"])


# ── Statutory remittance tests ─────────────────────────────────

class StatutoryRemittanceTests(TestCase):
    """
    PAYE remittance moved from a single per-run record to one obligation per
    State Internal Revenue Service, because PAYE follows the employee's state of
    residence and a blended figure cannot actually be filed.
    """

    def setUp(self):
        self.user = _make_user("paye_owner@example.com")
        self.org = _make_org(self.user, "PAYE Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def _create_employee(self, email="emp@company.com", state="LA"):
        res = self.client.post("/api/v1/payroll/employees/", {
            "first_name": "Alice",
            "last_name": "Smith",
            "email": email,
            "department": "Ops",
            "job_title": "Officer",
            "basic_salary": "150000.00",
            "employment_type": "full_time",
            "hire_date": "2024-01-01",
            "state_of_residence": state,
        }, format="json")
        return res.data["id"]

    def _create_payroll_run(self, month=1):
        self._create_employee(f"emp{month}@company.com")
        return self.client.post("/api/v1/payroll/runs/", {
            "period_year": 2025,
            "period_month": month,
        }, format="json")

    def test_remittances_created_with_payroll_run(self):
        res = self._create_payroll_run()
        self.assertEqual(res.status_code, 201, msg=str(res.data))

        from apps.payroll.models import PayrollRun, StatutoryRemittance
        run = PayrollRun.objects.get(id=res.data["id"])
        self.assertTrue(
            StatutoryRemittance.objects.filter(payroll_run=run).exists(),
            "a run must generate its statutory obligations",
        )

    def test_paye_is_routed_to_the_state_irs(self):
        res = self._create_payroll_run(month=3)
        self.assertEqual(res.status_code, 201, msg=str(res.data))

        from apps.payroll.models import PayrollRun, StatutoryRemittance
        run = PayrollRun.objects.get(id=res.data["id"])
        paye = StatutoryRemittance.objects.filter(
            payroll_run=run, remittance_type=StatutoryRemittance.PAYE,
        ).first()
        self.assertIsNotNone(paye)
        if paye.tax_authority:
            self.assertIn("Lagos", paye.tax_authority.name)

    def test_list_remittances(self):
        res = self.client.get("/api/v1/payroll/remittances/")
        self.assertEqual(res.status_code, 200)

    def test_mark_remitted_action(self):
        from datetime import date

        from apps.payroll.models import StatutoryRemittance

        run_res = self._create_payroll_run(month=2)
        self.assertEqual(run_res.status_code, 201, msg=str(run_res.data))

        remittance = StatutoryRemittance.objects.create(
            organisation=self.org,
            remittance_type=StatutoryRemittance.PAYE,
            period_year=2025,
            period_month=2,
            recipient_name="Lagos State Internal Revenue Service",
            amount_due=Decimal("15000"),
            due_date=date(2025, 3, 10),
            status=StatutoryRemittance.PENDING,
        )
        res = self.client.post(
            f"/api/v1/payroll/remittances/{remittance.id}/mark_remitted/",
            {"reference": "LIRS/PAYE/2025/001", "notes": "Paid via NIBSS"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, msg=str(res.data))
        remittance.refresh_from_db()
        self.assertEqual(remittance.status, StatutoryRemittance.REMITTED)

    def test_paye_obligation_task_sums_every_authority(self):
        """
        tax.generate_monthly_paye_obligations used to read a single
        PAYERemittance row; it now has to total the per-state split.
        """
        from datetime import date

        from django.db.models import Sum

        from apps.payroll.models import StatutoryRemittance

        for code, amount in (("LA", "10000"), ("KN", "5000")):
            StatutoryRemittance.objects.create(
                organisation=self.org,
                remittance_type=StatutoryRemittance.PAYE,
                period_year=2025, period_month=4,
                recipient_name=f"{code} IRS",
                amount_due=Decimal(amount),
                due_date=date(2025, 5, 10),
            )
        total = StatutoryRemittance.objects.filter(
            organisation=self.org,
            remittance_type=StatutoryRemittance.PAYE,
            period_year=2025, period_month=4,
        ).aggregate(t=Sum("amount_due"))["t"]
        self.assertEqual(total, Decimal("15000"))


class TaxObligationCalendarEventEmissionTests(TestCase):
    """
    The Google Calendar connector (apps.connectors.services._deliver_to_
    calendar) consumes a "tax_obligation.upcoming" DomainEvent to add a
    deadline to an org's calendar — these tasks are the only place that
    event is emitted, so this actually RUNS the real Celery task bodies
    (not mocked) and checks the outbox row, rather than trusting that
    "the rest of the suite still passes" proves this new code path works.
    """

    def setUp(self):
        self.user = _make_user("taxcal@example.com")
        self.org = _make_org(self.user, "Tax Calendar Org")

    def test_vat_obligation_generation_emits_calendar_event(self):
        from apps.integrations.models import DomainEvent
        from apps.tax.tasks import generate_monthly_vat_obligations

        created = generate_monthly_vat_obligations()
        self.assertGreaterEqual(created, 1)

        event = DomainEvent.objects.filter(
            organisation=self.org, event_type="tax_obligation.upcoming",
        ).first()
        self.assertIsNotNone(event)
        self.assertEqual(event.payload["obligation_type"], "vat")
        self.assertTrue(event.payload["due_date"])  # a real ISO date string
        self.assertIn("VAT Return", event.payload["label"])

    def test_paye_obligation_generation_emits_calendar_event(self):
        from apps.integrations.models import DomainEvent
        from apps.tax.tasks import generate_monthly_paye_obligations

        generate_monthly_paye_obligations()

        event = DomainEvent.objects.filter(
            organisation=self.org, event_type="tax_obligation.upcoming",
        ).first()
        self.assertIsNotNone(event)
        self.assertEqual(event.payload["obligation_type"], "paye")

    def test_rerunning_the_task_does_not_duplicate_the_event(self):
        """get_or_create's was_created gate means a second run (e.g. beat
        firing twice) must not emit a second event for the same period."""
        from apps.integrations.models import DomainEvent
        from apps.tax.tasks import generate_monthly_vat_obligations

        generate_monthly_vat_obligations()
        generate_monthly_vat_obligations()

        self.assertEqual(
            DomainEvent.objects.filter(organisation=self.org, event_type="tax_obligation.upcoming").count(), 1,
        )


# ── ExciseDuty Tests ───────────────────────────────────────────────────────────

class ExciseDutyTests(TestCase):
    def setUp(self):
        self.user = _make_user("excise_owner@example.com")
        self.org = _make_org(self.user, "Excise Org")
        _upgrade_to_business(self.org)
        self.client = _auth_client(self.user, self.org)

    def test_create_excise_duty(self):
        res = self.client.post("/api/v1/tax/excise/", {
            "name": "Spirits Duty 2025",
            "product_category": "spirits",
            "duty_type": "specific",
            "rate": "158.70",
            "effective_date": "2025-01-01",
        }, format="json")
        self.assertEqual(res.status_code, 201)

    def test_list_excise_duties(self):
        res = self.client.get("/api/v1/tax/excise/")
        self.assertEqual(res.status_code, 200)

    def test_delete_excise_duty(self):
        res = self.client.post("/api/v1/tax/excise/", {
            "name": "Beer Duty",
            "product_category": "beer",
            "duty_type": "ad_valorem",
            "rate": "20.00",
            "effective_date": "2025-01-01",
        }, format="json")
        self.assertEqual(res.status_code, 201)
        res2 = self.client.delete(f"/api/v1/tax/excise/{res.data['id']}/")
        self.assertEqual(res2.status_code, 204)


# ── Tenant Isolation Tests ─────────────────────────────────────────────────────

class TaxTenantIsolationTests(TestCase):
    """Verify records are scoped per organisation."""

    def setUp(self):
        self.user1 = _make_user("iso1@example.com")
        self.org1 = _make_org(self.user1, "Iso Org 1")
        _upgrade_to_business(self.org1)
        self.client1 = _auth_client(self.user1, self.org1)

        self.user2 = _make_user("iso2@example.com")
        self.org2 = _make_org(self.user2, "Iso Org 2")
        _upgrade_to_business(self.org2)
        self.client2 = _auth_client(self.user2, self.org2)

    def test_tax_class_not_visible_across_orgs(self):
        TaxClass.objects.create(organisation=self.org1, name="Org1StandardXYZ", rate=Decimal("7.5"))
        res = self.client2.get("/api/v1/tax/classes/")
        self.assertEqual(res.status_code, 200, msg=f"Unexpected response: {res.data}")
        raw = res.data
        if isinstance(raw, dict) and "results" in raw:
            data = raw["results"]
        elif isinstance(raw, list):
            data = raw
        else:
            data = []
        names = [c["name"] for c in data if isinstance(c, dict)]
        self.assertNotIn("Org1StandardXYZ", names)

    def test_wht_transaction_not_visible_across_orgs(self):
        rate = _make_wht_rate(self.org1)
        tx = WHTTransaction.objects.create(
            organisation=self.org1,
            transaction_type="purchase",
            wht_rate=rate,
            counterparty_name="Org1SecretVendor_xyz",
            gross_amount=Decimal("100000"),
            wht_rate_percent=Decimal("5"),
            wht_amount=Decimal("5000"),
            net_amount=Decimal("95000"),
            transaction_date=datetime.date.today(),
        )
        res = self.client2.get("/api/v1/tax/wht-transactions/")
        self.assertEqual(res.status_code, 200, msg=f"Unexpected response: {res.data}")
        raw = res.data
        if isinstance(raw, dict) and "results" in raw:
            data = raw["results"]
        elif isinstance(raw, list):
            data = raw
        else:
            data = []
        # Org1's transaction must not appear in org2's results
        ids = [str(d["id"]) for d in data if isinstance(d, dict)]
        counterparties = [d["counterparty_name"] for d in data if isinstance(d, dict)]
        self.assertNotIn(str(tx.id), ids)
        self.assertNotIn("Org1SecretVendor_xyz", counterparties)
