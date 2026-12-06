"""
Security findings F6 and F7: casualty write-offs.

F6: a manager who raises a casualty write-off cannot approve it themselves. It waits for a different
    owner or admin. An owner may approve their own, and that is flagged "self-approved" in the audit log.
F7: the report upload goes through the shared file check, is stored under the organisation's own folder,
    and can only be downloaded by that organisation.
"""
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.core.models import AuditLog
from apps.inventory.models import StockItem, StockMovement
from apps.inventory.test_wpd_casualty import ADJ, CasualtyBase, D, report
from apps.inventory.models import StockWriteOffRequest
from apps.sales.test_new_sale_and_invoice import _client, _user
from apps.tenancy.services import OrganisationService

REQ = "/api/v1/inventory/writeoff-requests/"


class SecondApproverTests(CasualtyBase):
    def on_hand(self):
        return StockItem.objects.get(organisation=self.org, product=self.product).quantity_on_hand

    def losses(self):
        return StockMovement.objects.filter(organisation=self.org, movement_type="adjustment_out").count()

    def test_the_owner_may_approve_their_own_and_it_is_flagged(self):
        res = self.adjust()
        self.assertEqual(res.status_code, 201, res.data)
        row = AuditLog.objects.filter(organisation_id=self.org.id, object_repr__icontains="self-approved").first()
        self.assertIsNotNone(row)
        self.assertEqual(row.user_id, self.user.id)
        self.assertEqual(self.on_hand(), D("1000"))

    def test_a_managers_write_off_waits_and_moves_nothing(self):
        res = self.adjust(client=self.staff_client("manager"))
        self.assertEqual(res.status_code, 202, res.data)
        self.assertEqual(res.data["status"], "pending")
        self.assertEqual(self.losses(), 0)
        self.assertEqual(self.on_hand(), D("2000"))

    def test_a_different_admin_can_approve_and_the_stock_then_moves(self):
        res = self.adjust(client=self.staff_client("manager"))
        req_id = res.data["id"]
        ok = self.staff_client("admin").post(f"{REQ}{req_id}/approve/", {}, format="json")
        self.assertEqual(ok.status_code, 200, ok.data)
        m = StockMovement.objects.get(id=ok.data["movement_id"])
        self.assertNotEqual(m.approved_by_id, m.created_by_id)
        self.assertEqual(m.reason_code, "fire")
        self.assertTrue(m.attachment)
        self.assertEqual(self.on_hand(), D("1000"))
        again = self.api.post(f"{REQ}{req_id}/approve/", {}, format="json")
        self.assertEqual(again.status_code, 422)
        self.assertEqual(self.losses(), 1)

    def test_the_person_who_asked_cannot_approve_even_as_admin(self):
        admin = self.staff_client("admin")
        res = self.adjust(client=admin)
        self.assertEqual(res.status_code, 202, res.data)
        no = admin.post(f"{REQ}{res.data['id']}/approve/", {}, format="json")
        self.assertEqual(no.status_code, 422)
        self.assertIn("someone else", no.data["error"])
        self.assertEqual(self.losses(), 0)
        yes = self.api.post(f"{REQ}{res.data['id']}/approve/", {}, format="json")
        self.assertEqual(yes.status_code, 200, yes.data)

    def test_a_manager_cannot_approve(self):
        res = self.adjust(client=self.staff_client("manager"))
        self.assertEqual(self.staff_client("manager").post(f"{REQ}{res.data['id']}/approve/", {}, format="json").status_code, 403)

    def test_rejecting_moves_nothing(self):
        res = self.adjust(client=self.staff_client("manager"))
        no = self.api.post(f"{REQ}{res.data['id']}/reject/", {"note": "no proof"}, format="json")
        self.assertEqual(no.status_code, 200, no.data)
        self.assertEqual(StockWriteOffRequest.objects.get(id=res.data["id"]).status, "rejected")
        self.assertEqual(self.losses(), 0)
        self.assertEqual(self.api.post(f"{REQ}{res.data['id']}/approve/", {}, format="json").status_code, 422)

    def test_normal_adjustments_are_not_held_up(self):
        res = self.adjust(client=self.staff_client("manager"), quantity="-10", reason_code="counting_difference",
                          reason="count was short", attachment=None)
        self.assertEqual(res.status_code, 201, res.data)

    def test_another_organisation_cannot_see_or_decide_a_request(self):
        res = self.adjust(client=self.staff_client("manager"))
        other = _user("wo_other@example.com")
        org_b = OrganisationService.create_organisation(name="Other", owner=other, extra={"currency": "NGN", "country": "NG"})
        cb = _client(other, org_b)
        self.assertEqual(cb.post(f"{REQ}{res.data['id']}/approve/", {}, format="json").status_code, 404)
        self.assertEqual(cb.get(f"{REQ}{res.data['id']}/attachment/").status_code, 404)
        self.assertNotIn(res.data["id"], [r["id"] for r in cb.get(REQ).data["results"]])


class ReportUploadTests(CasualtyBase):
    def test_a_file_that_is_not_what_its_name_says_is_refused(self):
        fake = SimpleUploadedFile("report.pdf", b"MZ\x90\x00 not a pdf at all, just a program", content_type="application/pdf")
        res = self.adjust(attachment=fake)
        self.assertEqual(res.status_code, 400, getattr(res, "data", None))
        self.assertEqual(StockMovement.objects.filter(organisation=self.org, movement_type="adjustment_out").count(), 0)

    def test_the_file_is_stored_under_the_organisations_own_folder(self):
        res = self.adjust()
        m = StockMovement.objects.get(id=res.data["id"])
        self.assertTrue(m.attachment.name.startswith(f"stock_writeoff_docs/{self.org.id}/"), m.attachment.name)

    def test_download_works_for_the_organisation_and_is_404_for_others(self):
        res = self.adjust()
        url = f"/api/v1/inventory/movements/{res.data['id']}/attachment/"
        ok = self.api.get(url)
        self.assertEqual(ok.status_code, 200)
        self.assertIn(b"%PDF", b"".join(ok.streaming_content))
        other = _user("wo_other2@example.com")
        org_b = OrganisationService.create_organisation(name="Other2", owner=other, extra={"currency": "NGN", "country": "NG"})
        self.assertEqual(_client(other, org_b).get(url).status_code, 404)
        self.assertIn(APIClientStatus(url), (401, 403))


def APIClientStatus(url):
    from rest_framework.test import APIClient
    return APIClient().get(url).status_code
