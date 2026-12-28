"""A1 to A3 (accountant gate): a retry after a lost reply gets the SAVED answer; the 72 hour rule; caps."""

from datetime import timedelta
from decimal import Decimal as D

from django.utils import timezone

from apps.accounting.models import FinancialPeriod
from apps.core.models import AuditLog
from apps.sales.models import Invoice, SalePayment

from .test_build_10_sale_payment import SALES, PhoneMoneyBase, body, code


def lock_this_month(org):
    today = timezone.localdate()
    FinancialPeriod.objects.create(organisation=org, year=today.year, month=today.month, is_locked=True)


class PaymentReplayTest(PhoneMoneyBase):
    def test_replay_of_a_full_payment_gives_the_saved_reply_and_one_row(self):
        inv = self.credit_invoice("2000")
        first = self.pay(inv, "2000.00", key="pay-1")
        self.assertEqual(first.status_code, 201, first.content)
        again = self.pay(inv, "2000.00", key="pay-1")                  # lost reply, same body, invoice now paid
        self.assertEqual((again.status_code, body(again)), (201, body(first)))
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 1)
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.amount_paid), ("paid", D("2000.00")))

    def test_replay_when_the_amount_now_exceeds_the_remaining_balance(self):
        inv = self.credit_invoice("2000")
        first = self.pay(inv, "1500.00", key="pay-2")
        self.assertEqual(first.status_code, 201)
        self.pay(inv, "300.00", key="pay-3")                           # balance is now 200, retry of 1500 is "too big"
        again = self.pay(inv, "1500.00", key="pay-2")
        self.assertEqual((again.status_code, body(again)), (201, body(first)))
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 2)

    def test_a_true_overpayment_on_a_new_key_is_still_refused(self):
        inv = self.credit_invoice("2000")
        self.pay(inv, "1500.00", key="pay-4")
        r = self.pay(inv, "1500.00", key="pay-5")
        self.assertEqual((r.status_code, code(r)), (422, "exceeds_balance"))
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 1)

    def test_a_paid_invoice_on_a_new_key_is_still_not_payable(self):
        inv = self.credit_invoice("2000")
        self.pay(inv, "2000.00", key="pay-6")
        r = self.pay(inv, "10.00", key="pay-7")
        self.assertEqual((r.status_code, code(r)), (422, "invoice_not_payable"))

    def test_same_key_with_a_different_body_is_still_a_409(self):
        inv = self.credit_invoice("2000")
        self.pay(inv, "2000.00", key="pay-8")
        r = self.pay(inv, "1000.00", key="pay-8")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 1)

    def test_replay_after_the_month_is_locked_gives_the_saved_reply(self):
        inv = self.credit_invoice("2000")
        first = self.pay(inv, "500.00", key="pay-9")
        lock_this_month(self.org)
        again = self.pay(inv, "500.00", key="pay-9")
        self.assertEqual((again.status_code, body(again)), (201, body(first)))
        new = self.pay(inv, "100.00", key="pay-10")
        self.assertEqual((new.status_code, code(new)), (422, "period_locked"))

    def test_another_person_with_the_same_key_gets_no_free_pass(self):
        from .build_helpers import add_member, make_user, phone_for
        inv = self.credit_invoice("2000")
        self.pay(inv, "2000.00", key="shared")
        other = make_user("tunde")
        add_member(self.org, other, "manager", "full")
        c, _ = phone_for(other, self.org, "full", n=2)
        r = c.post(f"{SALES}{inv.id}/pay/", {"amount": "2000.00", "method": "cash"}, format="json",
                   HTTP_IDEMPOTENCY_KEY="shared")
        self.assertEqual((r.status_code, code(r)), (422, "invoice_not_payable"))


class SaleReplayTest(PhoneMoneyBase):
    def test_replay_after_the_month_is_locked_gives_the_saved_invoice(self):
        first = self.sell(key="sale-1")
        self.assertEqual(first.status_code, 201, first.content)
        lock_this_month(self.org)
        again = self.sell(key="sale-1")
        self.assertEqual((again.status_code, body(again)["id"]), (201, body(first)["id"]))
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 1)
        new = self.sell(key="sale-2")
        self.assertEqual((new.status_code, code(new)), (422, "period_locked"))

    def test_same_key_other_body_is_a_409_even_when_locked(self):
        self.sell(key="sale-3")
        lock_this_month(self.org)
        r = self.sell(self.sale_body(qty="3"), key="sale-3")
        self.assertEqual(r.status_code, 409, r.content)


class StaleRuleTest(PhoneMoneyBase):
    def at(self, **delta):
        return (timezone.now() - timedelta(**delta)).isoformat()

    def post_sale(self, stamp, key):
        extra = {"HTTP_X_CLIENT_CREATED_AT": stamp} if stamp is not None else {}
        return self.client_.post(SALES, self.sale_body(), format="json", HTTP_IDEMPOTENCY_KEY=key, **extra)

    def test_header_is_optional(self):
        self.assertEqual(self.post_sale(None, "s-0").status_code, 201)

    def test_older_than_72_hours_is_refused_with_the_plain_message(self):
        r = self.post_sale(self.at(hours=73), "s-1")
        self.assertEqual((r.status_code, code(r)), (422, "stale_offline_request"))
        self.assertEqual(body(r)["error"]["message"],
                         "This was saved on the phone more than 3 days ago. "
                         "Check the Audity desktop app before recording it again.")
        self.nothing_written()
        inv = self.credit_invoice("1000")
        r = self.client_.post(f"{SALES}{inv.id}/pay/", {"amount": "10.00", "method": "cash"}, format="json",
                              HTTP_IDEMPOTENCY_KEY="s-1p", HTTP_X_CLIENT_CREATED_AT=self.at(hours=73))
        self.assertEqual((r.status_code, code(r)), (422, "stale_offline_request"))
        self.assertEqual(SalePayment.objects.filter(invoice=inv).count(), 0)

    def test_just_inside_72_hours_is_accepted_and_the_device_time_is_kept(self):
        stamp = self.at(hours=71)
        r = self.post_sale(stamp, "s-2")
        self.assertEqual(r.status_code, 201, r.content)
        inv = Invoice.objects.get(pk=body(r)["id"])
        self.assertRegex(inv.notes, r"^Saved on the phone at \d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}$")
        self.assertNotIn("T", inv.notes.replace("Saved on the phone at", ""))
        log = AuditLog.objects.filter(model_name="Invoice", object_id=str(inv.id)).order_by("-created_at").first()
        self.assertIn("client_created_at", log.changes)

    def test_payment_keeps_the_device_time_in_the_audit_line(self):
        inv = self.credit_invoice("1000")
        r = self.client_.post(f"{SALES}{inv.id}/pay/", {"amount": "10.00", "method": "cash"}, format="json",
                              HTTP_IDEMPOTENCY_KEY="s-3", HTTP_X_CLIENT_CREATED_AT=self.at(hours=2))
        self.assertEqual(r.status_code, 201, r.content)
        log = AuditLog.objects.filter(model_name="SalePayment", object_id=str(body(r)["id"])).first()
        self.assertIn("client_created_at", log.changes)

    def test_future_time_beyond_5_minutes_is_refused_but_a_little_clock_drift_is_fine(self):
        future = (timezone.now() + timedelta(minutes=30)).isoformat()
        r = self.post_sale(future, "s-4")
        self.assertEqual((r.status_code, code(r)), (400, "invalid_client_time"))
        near = (timezone.now() + timedelta(minutes=3)).isoformat()
        self.assertEqual(self.post_sale(near, "s-5").status_code, 201)

    def test_unreadable_time_is_refused(self):
        for bad in ("yesterday", "2026-12-20 10:00:00", "12345"):
            r = self.post_sale(bad, f"s-bad-{bad[:4]}")
            self.assertEqual((r.status_code, code(r)), (400, "invalid_client_time"), bad)

    def test_a_retry_of_an_old_saved_item_still_gets_its_saved_answer(self):
        first = self.post_sale(self.at(hours=70), "s-6")
        self.assertEqual(first.status_code, 201)
        again = self.post_sale(self.at(hours=70), "s-6")          # same stamp, now it would be inside 72h still
        self.assertEqual(body(again)["id"], body(first)["id"])


class CapsTest(PhoneMoneyBase):
    def test_daily_entry_cap_is_100_and_money_caps_are_the_tax_advisers(self):
        from django.conf import settings
        self.assertEqual(settings.MOBILE_DAILY_MAX_COUNT, 100)
        self.assertEqual(str(settings.MOBILE_SALE_MAX_AMOUNT), "1000000")
        self.assertEqual(str(settings.MOBILE_PAYMENT_MAX_AMOUNT), "1000000")
        self.assertEqual(str(settings.MOBILE_DAILY_MAX_AMOUNT), "3000000")

    def test_payment_over_the_per_entry_cap_uses_the_friendly_phone_limit_text(self):
        inv = self.credit_invoice("1200000")
        r = self.pay(inv, "1000000.01")
        self.assertEqual((r.status_code, code(r)), (422, "above_phone_limit"))
        self.assertEqual(body(r)["error"]["message"],
                         "This amount is above the phone limit of 1,000,000.00 for one payment. Record it on the desktop.")


class ReadableNoteTest(PhoneMoneyBase):
    def test_note_is_in_lagos_time_without_seconds_or_microseconds(self):
        from django.test import override_settings
        stamp = timezone.now().replace(microsecond=907000) - timedelta(hours=1)
        with override_settings(TIME_ZONE="Africa/Lagos"):
            r = self.client_.post(SALES, self.sale_body(), format="json", HTTP_IDEMPOTENCY_KEY="note-1",
                                  HTTP_X_CLIENT_CREATED_AT=stamp.isoformat())
            self.assertEqual(r.status_code, 201, r.content)
            local = timezone.localtime(stamp)
            expected = f"Saved on the phone at {local.day} {local:%b %Y, %H:%M}"
        self.assertEqual(Invoice.objects.get(pk=body(r)["id"]).notes, expected)
        self.assertNotIn(".907", expected)


class ProductTaxTypeTest(PhoneMoneyBase):
    def test_tax_type_is_on_the_phone_product_output_and_nothing_else_leaks(self):
        from apps.mobile import allowlist
        self.assertIn("tax_type", allowlist.OUT_PRODUCT)
        r = self.client_.get("/api/v1/inventory/products/")
        self.assertEqual(r.status_code, 200, r.content)
        row = body(r)["results"][0]
        self.assertIn("tax_type", row)
        self.assertTrue(set(row) <= set(allowlist.OUT_PRODUCT), set(row) - set(allowlist.OUT_PRODUCT))
        self.assertNotIn("organisation", row)
        self.assertNotIn("inventory_account", row)
