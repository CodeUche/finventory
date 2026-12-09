"""Partner access cannot be regained by an old invite link; client email accounts stay private."""
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from apps.core.middleware import SENTINEL, _set_org
from apps.tenancy.models import (
    CommissionLedger, EmailConfig, Membership, PartnerAccessRequest, PartnerClientLink,
)
from apps.tenancy.test_partner_screens_under_rls import Base, T, member


class OldInviteLink(Base):
    def make_invite(self):
        res = self.call("post", f"{T}/organisations/{self.a.id}/generate-partner-invite/",
                        user=self.owner_a, org=self.a, data={"partner_email": self.partner.email})
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        return res.data["token"], res.data

    def row(self):
        _set_org(str(self.a.id))
        try:
            return PartnerAccessRequest.objects.get(partner=self.profile, organisation=self.a)
        finally:
            _set_org(SENTINEL)

    def accept(self, token):
        return self.call("post", f"{T}/partner/accept-invite/", data={"token": token})

    def test_rejected_invite_link_stops_working(self):
        token, _ = self.make_invite()
        pk = self.row().id
        res = self.call("post", f"{T}/organisations/{self.a.id}/partner-requests/{pk}/reject/",
                        user=self.owner_a, org=self.a, data={})
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(self.accept(token).status_code, 400)

    def test_asking_again_cannot_use_an_old_unused_invite_link(self):
        token, _ = self.make_invite()
        pk = self.row().id
        # owner withdraws the invite by rejecting, partner then asks again by themselves
        _set_org(str(self.a.id))
        PartnerAccessRequest.objects.filter(id=pk).update(status="withdrawn")
        _set_org(SENTINEL)
        res = self.call("post", f"{T}/partner/request-access/", data={"organisation_id": str(self.a.id)})
        self.assertEqual(res.status_code, 201, getattr(res, "data", None))
        self.assertEqual(self.row().status, "pending")
        self.assertEqual(self.accept(token).status_code, 400)
        self.assertFalse(PartnerClientLink.objects.filter(partner=self.profile, organisation=self.a).exists())
        self.assertFalse(Membership.objects.filter(user=self.partner, organisation=self.a).exists())

    def test_a_real_invite_still_works(self):
        token, _ = self.make_invite()
        self.assertEqual(self.accept(token).status_code, 200)


class ClientMailAccountStaysPrivate(Base):
    def test_partner_cannot_send_through_a_clients_email_account(self):
        self.link(self.a)
        self.a.email = "client-a@example.com"
        self.a.save(update_fields=["email"])
        _set_org(str(self.a.id))
        EmailConfig.objects.create(
            organisation=self.a, smtp_host="smtp.client.example", smtp_port=587, smtp_username="u",
            smtp_password="p", from_name="Client A", from_email="boss@client-a.example", is_active=True)
        _set_org(SENTINEL)
        body = {"client_org": str(self.a.id), "issue_date": str(date.today()), "due_date": str(date.today()),
                "tax_rate": "0", "items": [{"description": "Retainer", "quantity": 1, "unit_price": "1000.00"}]}
        pk = self.call("post", f"{T}/partner-invoices/", data=body).data["id"]
        with patch("smtplib.SMTP") as smtp:
            smtp.return_value.__enter__.return_value = MagicMock()
            res = self.call("post", f"{T}/partner-invoices/{pk}/send/", org=self.a)  # client named in header
        self.assertEqual(res.status_code, 400, getattr(res, "data", None))
        smtp.assert_not_called()


class CommissionOnHeaderBusiness(Base):
    def test_a_viewer_who_is_a_partner_cannot_spend_credit_on_that_business(self):
        CommissionLedger.objects.create(
            partner_profile=self.profile, event_type="subscription_payment",
            commission_amount=Decimal("500000.00"), status="confirmed", reference="seed")
        _set_org(str(self.b.id))
        member(self.b, self.partner, "viewer")
        _set_org(SENTINEL)
        self.b.refresh_from_db()
        res = self.call("post", f"{T}/partner/commission/apply/", org=self.b,
                        data={"subscription_id": str(self.b.subscription_id), "amount_to_apply": "1000.00"})
        self.assertEqual(res.status_code, 403, getattr(res, "data", None))
        self.assertEqual(CommissionLedger.objects.filter(event_type="credit_applied").count(), 0)
