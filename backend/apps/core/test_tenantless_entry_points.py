"""
Every other way into the system that arrives with no tenant, run as the
restricted database role: provider callbacks, the Telegram bot, API keys,
invitation links and background jobs.

PostgreSQL only (SQLite has no row-level security).
"""

import hashlib
import hmac
import json
import time
import unittest
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.authentication.models import User
from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role, rls_available
from apps.payments.test_webhooks_under_rls import Merchant

needs_postgres = unittest.skipUnless(rls_available(), "PostgreSQL required")


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.a = Merchant("alpha")
        self.b = Merchant("bravo")
        self.seed()
        _set_org(SENTINEL)

    def seed(self):
        pass

    def tearDown(self):
        _set_org(SENTINEL)

    def owner_view(self):
        _set_org(SENTINEL)


@needs_postgres
@tag("rls")
class EInvoicing(_Base):
    def seed(self):
        from apps.einvoicing.models import FirsConfig, FirsSubmission
        FirsConfig.objects.update_or_create(
            organisation=self.a.org, defaults={"is_enrolled": True, "use_sandbox": True})
        self.submission = FirsSubmission.objects.create(
            organisation=self.a.org, invoice=self.a.invoice,
            status=FirsSubmission.Status.SUBMITTED, submission_ref="DTX-1")

    @override_settings(DIGITAX_WEBHOOK_SECRET="dtx-secret")
    def test_signed_irn_callback_clears_the_invoice(self):
        from apps.einvoicing.tasks import handle_irn_callback_task
        raw = json.dumps({"submission_ref": "DTX-1", "irn": "IRN-1", "csid": "C",
                          "invoice_number": "F-1", "qr_code": "cXI="}).encode()
        ts = str(int(time.time()))
        sig = hmac.new(b"dtx-secret", f"{ts}.{raw.decode()}".encode(), hashlib.sha256).hexdigest()
        run_now = lambda kwargs, countdown=0: handle_irn_callback_task(**kwargs)
        with patch.object(handle_irn_callback_task, "apply_async", side_effect=run_now), as_app_role():
            res = APIClient().post("/api/v1/einvoicing/webhook/", raw, content_type="application/json",
                                   HTTP_X_DIGITAX_SIGNATURE=f"t={ts},v1={sig}")
        self.assertEqual(res.status_code, 200, res.data)
        self.owner_view()
        self.a.invoice.refresh_from_db()
        self.assertEqual((self.a.invoice.firs_status, self.a.invoice.firs_irn), ("cleared", "IRN-1"))

    def test_invoice_jobs_can_find_their_invoice(self):
        from apps.einvoicing.tasks import request_irn, update_payment_status_firs
        with patch("apps.einvoicing.services.EInvoicingService.for_invoice", return_value=None), as_app_role():
            submitted = request_irn(str(self.a.invoice.id))
            paid = update_payment_status_firs(str(self.a.invoice.id))
        self.assertEqual(submitted["reason"], "not_enrolled")      # was invoice_not_found
        self.assertEqual(paid["reason"], "no_cleared_submission")  # was invoice_not_found

    def test_sandbox_batch_finds_the_config(self):
        from apps.einvoicing.tasks import run_sandbox_batch
        with patch("apps.einvoicing.sandbox_runner.SandboxTestRunner.run_pass_batch", return_value={}), \
                patch("apps.einvoicing.sandbox_runner.SandboxTestRunner.__init__", return_value=None), \
                as_app_role():
            result = run_sandbox_batch(str(self.a.org.id), "pass", 1)
        self.assertEqual(result["status"], "complete", result)

    def test_nightly_b2c_report_sees_bypassed_sales(self):
        from apps.einvoicing.models import FirsSubmission
        from apps.einvoicing.tasks import report_b2c_invoices
        self.submission.status = FirsSubmission.Status.BYPASSED
        self.submission.save(update_fields=["status"])
        _set_org(SENTINEL)
        svc = "apps.einvoicing.services."
        with patch(svc + "EInvoicingService.__init__", return_value=None), \
                patch(svc + "EInvoicingService.ensure_seller_registered", return_value="s"), \
                patch(svc + "EInvoicingService.ensure_buyer_registered", return_value="b"), \
                patch(svc + "EInvoicingService.ensure_items_registered", return_value={}), \
                patch(svc + "InvoiceJsonSerializer.build_invoice_payload", return_value={}), \
                patch(svc + "EInvoicingService.client", create=True) as client, as_app_role():
            client.create_invoice.return_value = {"id": "DTX-B2C"}
            result = report_b2c_invoices()
        self.assertEqual(result, {"reported": 1, "failed": 0})


@needs_postgres
@tag("rls")
class Connectors(_Base):
    def seed(self):
        from apps.connectors.models import Connector, ConnectorConnection
        self.Conn = ConnectorConnection
        self.tg = ConnectorConnection.objects.create(
            organisation=self.a.org, connector_key=Connector.TELEGRAM,
            status=ConnectorConnection.Status.PENDING, pending_session_token="CODE-A")
        self.drive = ConnectorConnection.objects.create(
            organisation=self.a.org, connector_key=Connector.GOOGLE_DRIVE,
            status=ConnectorConnection.Status.PENDING)

    def test_signed_nango_webhook_activates_the_connection(self):
        from apps.connectors import nango
        payload = {"type": "auth", "success": True, "connectionId": "n-1",
                   "providerConfigKey": "drive-int", "tags": {"organization_id": str(self.a.org.id)}}
        with patch.object(nango, "verify_webhook_signature", return_value=True), \
                patch.object(nango, "integration_id_for",
                             side_effect=lambda k: "drive-int" if k == "google_drive" else "x"), \
                as_app_role():
            res = APIClient().post("/api/v1/connectors/webhook/nango/", payload, format="json")
        self.assertEqual(res.data, {"status": "ok"})
        self.owner_view()
        self.drive.refresh_from_db()
        self.assertEqual((self.drive.status, self.drive.nango_connection_id), ("active", "n-1"))

    def test_telegram_start_links_the_chat_that_holds_the_code(self):
        with patch("apps.connectors.telegram.verify_webhook_secret", return_value=True), \
                patch("apps.connectors.telegram.send_message"), as_app_role():
            for code, chat in (("WRONG", 1), ("CODE-A", 42)):
                APIClient().post("/api/v1/connectors/webhook/telegram/",
                                 {"message": {"text": f"/start {code}", "chat": {"id": chat}}}, format="json")
        self.owner_view()
        self.tg.refresh_from_db()
        self.assertEqual((self.tg.status, self.tg.config.get("chat_id")), ("active", 42))

    def test_drive_upload_job_finds_the_connection(self):
        from apps.connectors.tasks import upload_pdf_to_drive
        self.drive.status = self.Conn.Status.ACTIVE
        self.drive.save(update_fields=["status"])
        _set_org(SENTINEL)
        with patch("apps.connectors.drive.GoogleDriveService.upload_pdf", return_value=(True, "")), as_app_role():
            result = upload_pdf_to_drive(str(self.a.org.id), "x.pdf", "eA==")
        self.assertEqual(result, {"ok": True})


@needs_postgres
@tag("rls")
class ApiKeys(_Base):
    def seed(self):
        from apps.integrations.models import OrganisationAPIKey
        from apps.integrations.services import IntegrationEventService
        self.key, prefix, digest = OrganisationAPIKey.generate_key()
        OrganisationAPIKey.objects.create(organisation=self.a.org, name="zap", key_prefix=prefix, key_hash=digest)
        IntegrationEventService.emit(self.a.org, "invoice.created", {"who": "alpha"})
        IntegrationEventService.emit(self.b.org, "invoice.created", {"who": "bravo"})

    def test_an_api_key_works_and_sees_only_its_own_org(self):
        with as_app_role():
            res = APIClient().get("/api/v1/integrations/zapier/triggers/invoice.created/",
                                  HTTP_X_API_KEY=self.key, HTTP_X_ORGANISATION_ID=str(self.b.org.id))
            bad = APIClient().get("/api/v1/integrations/zapier/triggers/invoice.created/",
                                  HTTP_X_API_KEY=self.key[:-1] + "!")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertNotIn("bravo", str(res.data))
        self.assertIn("alpha", str(res.data))
        self.assertEqual(bad.status_code, 401)


@needs_postgres
@tag("rls")
class InvitationLinks(_Base):
    def seed(self):
        from apps.tenancy.models import Invitation
        self.guest = User.objects.create_user(
            email=f"guest_{uuid.uuid4().hex[:6]}@example.com", password="TestPass123!",
            first_name="G", last_name="U", is_verified=True)
        make = lambda org, inviter: Invitation.objects.create(
            organisation=org, email=self.guest.email, role="staff", invited_by=inviter,
            expires_at=timezone.now() + timedelta(days=3))
        self.inv_a = make(self.a.org, self.a.user)
        self.inv_b = make(self.b.org, self.b.user)
        self.client_guest = APIClient()
        self.client_guest.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.guest).access_token}")

    URL = "/api/v1/tenancy/organisations/"

    def test_preview_from_the_email_link(self):
        with as_app_role():
            res = APIClient().get(f"{self.URL}preview_invitation/?token={self.inv_a.token}")
            junk = APIClient().get(f"{self.URL}preview_invitation/?token=junk")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["org_name"], self.a.org.name)
        self.assertEqual(junk.status_code, 404)

    def test_decline_from_the_email_link(self):
        with as_app_role():
            APIClient().post(f"{self.URL}reject_invitation/", {"token": str(self.inv_a.token)}, format="json")
        self.owner_view()
        self.inv_a.refresh_from_db()
        self.inv_b.refresh_from_db()
        self.assertEqual((self.inv_a.is_rejected, self.inv_b.is_rejected), (True, False))

    def test_list_and_accept(self):
        from apps.tenancy.models import Membership
        with as_app_role():
            mine = self.client_guest.get(f"{self.URL}my_invitations/")
            accepted = self.client_guest.post(
                f"{self.URL}accept_invitation/", {"token": str(self.inv_a.token)}, format="json")
        self.assertEqual(len(mine.data), 2, mine.data)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.owner_view()
        self.assertEqual(list(Membership.objects.filter(user=self.guest).values_list("organisation_id", flat=True)),
                         [self.a.org.id])


@needs_postgres
@tag("rls")
class PayrollJobs(_Base):
    def seed(self):
        from apps.payroll.models import Employee, PayrollRun, PayslipLine, StatutoryRemittance
        emp = Employee.objects.create(organisation=self.a.org, employee_id="E1", first_name="No",
                                      last_name="Email", job_title="x", hire_date=date(2025, 1, 1))
        self.run_ = PayrollRun.objects.create(organisation=self.a.org, run_number="R1", period_year=2026,
                                              period_month=1, processed_by=self.a.user)
        PayslipLine.objects.create(organisation=self.a.org, payroll_run=self.run_, employee=emp)
        StatutoryRemittance.objects.create(organisation=self.a.org, remittance_type=StatutoryRemittance.PAYE,
                                           period_year=2026, period_month=1, due_date=date(2026, 2, 10))

    def test_payslip_job_finds_the_run(self):
        from apps.payroll.tasks import send_payslips_async
        with as_app_role():
            result = send_payslips_async(str(self.run_.id))
        self.assertEqual(result, {"sent": 0, "failed": 0, "skipped": 1})

    def test_overdue_remittances_are_counted(self):
        from apps.payroll.tasks import flag_overdue_remittances
        with as_app_role():
            self.assertEqual(flag_overdue_remittances(), 1)
