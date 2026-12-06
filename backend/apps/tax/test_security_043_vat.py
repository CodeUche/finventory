"""
Security finding F17 (and the F16 checks on the bill VAT preview): input VAT somebody TYPES on a bill line
may not be more than the standard rate on that line (plus the larger of NGN 1 or 1 percent) unless a reason
is given, and the reason is written to the audit log.
"""
from decimal import Decimal as D

from rest_framework.exceptions import ValidationError

from apps.accounting.tests import _auth_client
from apps.core.models import AuditLog
from apps.tax.test_wpb_purchases_tax import Base


class TypedInputVat(Base):
    def line(self, vat, **extra):
        return {"description": "W", "quantity": D("10"), "unit_cost": D("100"), "product_id": self.product.id,
                "vat_amount": D(vat), **extra}

    def test_the_standard_amount_and_a_small_difference_go_through(self):
        for vat in ("75", "76", "0"):       # 7.5% of 1,000 = 75; the allowance is NGN 1
            self.bill([self.line(vat)], ref=f"R-{vat}")

    def test_far_too_much_is_refused_without_a_reason(self):
        with self.assertRaises(ValidationError) as ctx:
            self.bill([self.line("200")], ref="R-200")
        self.assertIn("more than the standard rate", str(ctx.exception.detail))

    def test_a_reason_lets_it_through_and_is_audited(self):
        self.bill([self.line("200", vat_excess_reason="Supplier also charged VAT on freight")], ref="R-why")
        log = AuditLog.objects.filter(organisation_id=self.org.id, model_name="Bill",
                                      object_repr__icontains="above the standard").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.changes["vat_amount"]["new"], "200.00")
        self.assertIn("freight", log.changes["reason"]["new"])

    def test_a_too_short_reason_does_not_count(self):
        with self.assertRaises(ValidationError):
            self.bill([self.line("200", vat_excess_reason="no")], ref="R-no")

    def test_the_api_gives_a_400_and_accepts_the_reason(self):
        c = _auth_client(self.user, self.org)
        body = {"supplier": str(self.sup.id), "issue_date": "2026-03-10", "due_date": "2026-04-10", "reference": "API-1",
                "items": [{"description": "W", "quantity": "10", "unit_cost": "100", "vat_amount": "300"}]}
        r = c.post("/api/v1/bills/", body, format="json")
        self.assertEqual(r.status_code, 400, r.data)
        body["items"][0]["vat_excess_reason"] = "Import duty VAT shown on the invoice"
        r = c.post("/api/v1/bills/", body, format="json")
        self.assertEqual(r.status_code, 201, r.data)


class VatPreviewInput(Base):
    def test_bad_ids_and_lines_are_a_400(self):
        c = _auth_client(self.user, self.org)
        url = "/api/v1/bills/vat-preview/"
        self.assertEqual(c.post(url, {"supplier": "nope", "items": []}, format="json").status_code, 400)
        self.assertEqual(c.post(url, {"items": ["x", 3]}, format="json").status_code, 400)
        self.assertEqual(c.post(url, {"items": {"a": 1}}, format="json").status_code, 400)
        self.assertEqual(c.post(url, {"supplier": str(self.sup.id), "items": [{"vat_amount": "75"}]},
                                format="json").status_code, 200)
