"""
Security finding F2: tax a customer withheld from a payment.

* An amount may only be sent together with a rate or a kind of payment.
* Up to the system's own figure (plus a small tolerance: the larger of NGN 1 or 1 percent) goes through.
* More than that needs a manager (or above) AND a certificate reference.
* Every withholding writes who, how much and at which rate to the audit log.
Invoice 2,150 = 2,000 + 150 VAT; 10 percent of 2,000 = 200.
"""
from apps.core.models import AuditLog
from apps.sales.cash_models import SaleWithholding
from apps.sales.test_new_sale_and_invoice import D, URL
from apps.sales.test_wpd_cash_handling import CashBase


class WhtGuard(CashBase):
    def pay_as(self, client, inv, **extra):
        return client.post(f"{URL}{inv.id}/pay/",
                           {"amount": "2150.00", "method": "bank_transfer", **extra}, format="json")

    def test_an_amount_alone_is_refused(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_amount="100.00")
        self.assertEqual(res.status_code, 422, res.data)
        self.assertEqual(inv.payments.count(), 0)

    def test_the_systems_own_figure_and_a_small_difference_pass_without_a_certificate(self):
        for amt in ("200.00", "201.00", "202.00"):          # tolerance = max(1, 1% of 200 = 2)
            inv = self.credit_invoice()
            res = self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount=amt)
            self.assertEqual(res.status_code, 201, f"{amt}: {res.data}")

    def test_more_than_the_tolerance_needs_a_certificate_reference(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount="215.00")
        self.assertEqual(res.status_code, 422, res.data)
        self.assertIn("credit note", str(res.data).lower())
        self.assertEqual(inv.payments.count(), 0)
        res = self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount="215.00",
                            wht_certificate_reference="CN-77")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(SaleWithholding.objects.get(invoice=inv).amount, D("215"))

    def test_a_cashier_cannot_push_it_above_the_figure_even_with_a_reference(self):
        inv = self.credit_invoice()
        res = self.pay_as(self.staff_client("staff"), inv, wht_rate_percent="10", wht_amount="215.00",
                          wht_certificate_reference="CN-77")
        self.assertEqual(res.status_code, 422, res.data)
        self.assertIn("manager", str(res.data).lower())

    def test_a_manager_can_with_a_reference(self):
        inv = self.credit_invoice()
        res = self.pay_as(self.staff_client("manager"), inv, wht_rate_percent="10", wht_amount="215.00",
                          wht_certificate_reference="CN-77")
        self.assertEqual(res.status_code, 201, res.data)

    def test_the_audit_log_has_the_amount_the_rate_and_the_person(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount="200.00")
        row = AuditLog.objects.filter(model_name="SaleWithholding", organisation_id=self.org.id).latest("id")
        self.assertEqual(row.user_id, self.user.id)
        blob = str(row.changes)
        self.assertIn("200", blob)
        self.assertIn("10", blob)

    def test_the_above_proposal_case_is_flagged_in_the_audit_log(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount="215.00", wht_certificate_reference="CN-1")
        row = AuditLog.objects.filter(model_name="SaleWithholding", organisation_id=self.org.id).latest("id")
        self.assertIn("above", str(row.changes).lower())
