"""
Partner commission credit goes only to the partner's own subscription or a
linked client's. A partner invoice is marked "sent" only when an email was
really sent, using the partner's own email settings.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import patch, MagicMock

from apps.core.middleware import SENTINEL, _set_org
from apps.subscriptions.models import Plan, Subscription
from apps.tenancy.models import CommissionLedger, EmailConfig, PartnerClientLink, PartnerInvoice, PartnerProfile
from apps.tenancy.test_partner_screens_under_rls import T, Base, make_user


class CommissionApplyOwnership(Base):
    def setUp(self):
        super().setUp()
        CommissionLedger.objects.create(
            partner_profile=self.profile, event_type="subscription_payment",
            commission_amount=Decimal("500000.00"), status="confirmed", reference="seed-balance",
        )

    def apply(self, org, **kw):
        org.refresh_from_db()
        return self.call("post", f"{T}/partner/commission/apply/",
                         data={"subscription_id": str(org.subscription_id), "amount_to_apply": "1000.00"}, **kw)

    def spent(self):
        return CommissionLedger.objects.filter(event_type="credit_applied").count()

    def test_a_business_that_is_not_a_client_is_refused(self):
        self.assertIsNotNone(self.b.subscription_id)
        res = self.apply(self.b)
        self.assertEqual(res.status_code, 403, getattr(res, "data", None))
        self.assertEqual(self.spent(), 0)

    def test_a_removed_client_is_refused(self):
        self.link(self.b)
        _set_org(str(self.b.id))
        PartnerClientLink.objects.filter(organisation=self.b).update(is_active=False)
        _set_org(SENTINEL)
        self.assertEqual(self.apply(self.b).status_code, 403)
        self.assertEqual(self.spent(), 0)

    def test_another_partners_client_is_refused(self):
        other = PartnerProfile.objects.create(user=make_user("other-p"), firm_name="Other")
        _set_org(str(self.b.id))
        PartnerClientLink.objects.create(partner=other, organisation=self.b)
        _set_org(SENTINEL)
        self.assertEqual(self.apply(self.b).status_code, 403)
        self.assertEqual(self.spent(), 0)

    def test_the_partners_own_subscription_is_allowed(self):
        self.firm.refresh_from_db()
        res = self.call("post", f"{T}/partner/commission/apply/",
                        data={"subscription_id": str(self.firm.subscription_id), "amount_to_apply": "1000.00"})
        self.assertIn(res.status_code, (200, 400), getattr(res, "data", None))
        self.assertNotEqual(res.status_code, 403)

    def test_a_linked_client_is_allowed(self):
        self.link(self.a)
        res = self.apply(self.a)
        self.assertNotEqual(res.status_code, 403, getattr(res, "data", None))
        self.assertNotEqual(res.status_code, 404)


class CommissionApplyRepeatAndCap(Base):
    def setUp(self):
        super().setUp()
        CommissionLedger.objects.create(
            partner_profile=self.profile, event_type="subscription_payment",
            commission_amount=Decimal("500000.00"), status="confirmed", reference="seed-balance",
        )
        self.link(self.a)
        self.a.refresh_from_db()
        plan = Plan.objects.create(name="Audit Paid Plan", slug="audit-paid-plan", price=Decimal("22500.00"))
        Subscription.objects.filter(id=self.a.subscription_id).update(plan=plan, status="active")

    def apply(self, amount):
        return self.call("post", f"{T}/partner/commission/apply/",
                         data={"subscription_id": str(self.a.subscription_id), "amount_to_apply": amount})

    def spent(self):
        rows = CommissionLedger.objects.filter(event_type="credit_applied")
        return -sum((r.commission_amount for r in rows), Decimal("0"))

    def period_end(self):
        return Subscription.objects.get(id=self.a.subscription_id).current_period_end

    def test_only_the_plan_price_is_taken_when_more_is_offered(self):
        res = self.apply("50000.00")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(res.data["path"], "A")
        self.assertEqual(self.spent(), Decimal("22500.00"))
        # The credit is recorded as having paid for this period, so a later
        # checkout is not discounted by it a second time.
        from apps.subscriptions.models import PaymentHistory
        from apps.core.tenant_context import bound_to
        with bound_to(self.a.id):
            row = PaymentHistory.objects.get(subscription_id=self.a.subscription_id, provider="commission_credit")
        self.assertEqual(row.status, "succeeded")
        self.assertEqual(row.amount, Decimal("0"))
        self.assertEqual(row.expected_amount, Decimal("22500.00"))

    def test_credit_renewal_of_an_annual_plan_grants_a_full_year(self):
        from datetime import timedelta
        from django.utils import timezone
        annual = Plan.objects.create(
            name="Audit Annual Plan", slug="audit-annual-plan", price=Decimal("247500.00"),
            interval=Plan.Interval.ANNUAL,
        )
        Subscription.objects.filter(id=self.a.subscription_id).update(
            plan=annual, status="active", current_period_end=timezone.now() - timedelta(days=1),
        )
        res = self.apply("1000000.00")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(res.data["path"], "A")
        # The whole annual price is taken, no more, and the year is granted.
        self.assertEqual(self.spent(), Decimal("247500.00"))
        self.assertLess(
            abs(self.period_end() - (timezone.now() + timedelta(days=365))), timedelta(minutes=5),
        )

    def test_asking_again_does_not_renew_for_free(self):
        self.assertEqual(self.apply("22500.00").status_code, 200)
        renewed_until = self.period_end()
        res = self.apply("22500.00")
        self.assertEqual(res.status_code, 409, getattr(res, "data", None))
        self.assertEqual(self.period_end(), renewed_until)
        self.assertEqual(self.spent(), Decimal("22500.00"))


class PartnerInvoiceSend(Base):
    def setUp(self):
        super().setUp()
        self.link(self.a)
        self.a.email = "client-a@example.com"
        self.a.save(update_fields=["email"])
        body = {"client_org": str(self.a.id), "issue_date": str(date.today()), "due_date": str(date.today()),
                "tax_rate": "0", "items": [{"description": "Retainer", "quantity": 1, "unit_price": "1000.00"}]}
        res = self.call("post", f"{T}/partner-invoices/", data=body)
        self.assertEqual(res.status_code, 201, res.data)
        self.pk = res.data["id"]

    def status(self):
        return PartnerInvoice.objects.get(id=self.pk).status

    def test_without_email_settings_it_says_so_and_is_not_marked_sent(self):
        res = self.call("post", f"{T}/partner-invoices/{self.pk}/send/")
        self.assertEqual(res.status_code, 400, getattr(res, "data", None))
        self.assertIn("not sent", res.data["error"])
        self.assertEqual(self.status(), "draft")

    def test_with_email_settings_it_really_sends_then_marks_sent(self):
        _set_org(str(self.firm.id))
        EmailConfig.objects.create(
            organisation=self.firm, smtp_host="smtp.example.com", smtp_port=587, smtp_username="u",
            smtp_password="p", from_name="The Firm", from_email="firm@example.com", is_active=True,
        )
        _set_org(SENTINEL)
        with patch("smtplib.SMTP") as smtp:
            server = MagicMock()
            smtp.return_value.__enter__.return_value = server
            res = self.call("post", f"{T}/partner-invoices/{self.pk}/send/")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        server.sendmail.assert_called_once()
        self.assertEqual(server.sendmail.call_args[0][1], "client-a@example.com")
        self.assertEqual(self.status(), "sent")

    def test_if_the_mail_server_fails_it_is_not_marked_sent(self):
        _set_org(str(self.firm.id))
        EmailConfig.objects.create(
            organisation=self.firm, smtp_host="smtp.example.com", smtp_username="u", smtp_password="p",
            from_email="firm@example.com", is_active=True,
        )
        _set_org(SENTINEL)
        with patch("smtplib.SMTP", side_effect=OSError("down")):
            res = self.call("post", f"{T}/partner-invoices/{self.pk}/send/")
        self.assertEqual(res.status_code, 500)
        self.assertEqual(self.status(), "draft")
