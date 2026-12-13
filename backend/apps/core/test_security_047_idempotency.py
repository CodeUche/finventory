"""Security round 047: shorter key life, no personal data in saved answers, uploads hashed by content."""
from datetime import timedelta
from types import SimpleNamespace

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from apps.core.idempotency import _TTL_HOURS, _body_hash
from apps.core.models import IdempotencyRecord
from apps.payroll.models import Employee
from apps.payroll.tests import _auth_client, _make_org, _make_user, _upgrade_to_business


class SlimPayrollTests(TestCase):
    def setUp(self):
        self.user = _make_user("idem047@example.com")
        self.org = _make_org(self.user)
        _upgrade_to_business(self.org)
        self.api = _auth_client(self.user, self.org)

    def _post(self):
        return self.api.post("/api/v1/payroll/employees/", {
            "first_name": "Alice", "last_name": "Johnson", "email": "alice@company.com",
            "phone": "08011112222", "department": "Finance", "job_title": "Accountant",
            "basic_salary": "150000.00", "employment_type": "full_time", "hire_date": "2024-01-15",
            "bank_account_number": "0123456789",
        }, format="json", HTTP_IDEMPOTENCY_KEY="emp-1")

    def test_payroll_replay_is_created_once_and_stores_no_body(self):
        a = self._post()
        b = self._post()
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.data, b.data))
        self.assertEqual(Employee.objects.filter(organisation=self.org).count(), 1)
        self.assertEqual(str(a.data["id"]), str(b.data["id"]))
        rec = IdempotencyRecord.objects.get()
        self.assertNotIn("0123456789", rec.response_body)
        self.assertNotIn("alice@company.com", rec.response_body)
        self.assertNotIn("Johnson", rec.response_body)

    def test_ttl_is_seven_days(self):
        self.assertEqual(_TTL_HOURS, 24 * 7)
        self._post()
        rec = IdempotencyRecord.objects.get()
        self.assertLess(rec.expires_at, timezone.now() + timedelta(days=7, minutes=1))


class BodyHashUploadTests(TestCase):
    def _req(self, content):
        f = SimpleUploadedFile("receipt.png", content)
        return SimpleNamespace(data={"note": "x", "file": f}, FILES={"file": f})

    def test_same_name_different_bytes_hash_differently(self):
        self.assertNotEqual(_body_hash(self._req(b"AAAA")), _body_hash(self._req(b"BBBB")))

    def test_same_bytes_hash_the_same(self):
        self.assertEqual(_body_hash(self._req(b"AAAA")), _body_hash(self._req(b"AAAA")))
