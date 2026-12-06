"""
WP-A, idempotency: the key and the business record are written in ONE database transaction, with a
unique (organisation, key). A crash between "the sale committed" and "the reply was sent" can no
longer leave a sale with no key (a retry would make a second sale).
"""

from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.models import IdempotencyRecord
from apps.sales.models import Invoice, RefundRequest, SalePayment
from apps.sales.test_new_sale_and_invoice import D, URL, _client, _user
from apps.sales.test_wpa_refunds import REASON, WpaBase
from apps.tenancy.services import OrganisationService



def _h(raw):
    """The stored key ends with the SHA-256 of what the client sent (F10)."""
    import hashlib
    return hashlib.sha256(raw.encode()).hexdigest()


class SameTransactionTests(WpaBase):
    def post_key(self, key, **over):
        self.api.raise_request_exception = False
        return self.api.post(URL, self.payload(**over), format="json", HTTP_IDEMPOTENCY_KEY=key)

    def test_a_crash_after_the_sale_is_saved_leaves_neither_sale_nor_key(self):
        """The reproducer: the sale is built, then the reply fails. Before this change the sale stayed
        committed with no key, and the retry made a second sale."""
        with patch("apps.sales.views.InvoiceSerializer", side_effect=RuntimeError("boom after create")):
            res = self.post_key("crash-1")
        self.assertNotEqual(res.status_code, 201)
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 0)
        self.assertEqual(IdempotencyRecord.objects.filter(key__endswith=_h("crash-1")).count(), 0)
        ok = self.post_key("crash-1")
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 1)

    def test_a_crash_while_saving_the_key_rolls_the_sale_back_too(self):
        with patch.object(IdempotencyRecord, "save", side_effect=RuntimeError("disk full")):
            res = self.post_key("crash-2")
        self.assertNotEqual(res.status_code, 201)
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 0)

    def test_a_retry_returns_the_saved_sale_and_makes_no_second_one(self):
        a = self.post_key("sale-1")
        b = self.post_key("sale-1")
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(a.data["id"], b.data["id"])
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 1)
        self.assertEqual(self.on_hand(self.goods), D("98"))           # stock left once, not twice

    def test_the_key_row_belongs_to_the_organisation_and_is_unique_per_key(self):
        self.post_key("sale-2")
        rec = IdempotencyRecord.objects.get(key__endswith=_h("sale-2"))
        self.assertEqual(rec.organisation_id, self.org.id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            IdempotencyRecord.objects.create(
                user_id=self.user.id, organisation_id=self.org.id, key=rec.key, response_body="{}",
                response_status=201, expires_at=timezone.now())

    def test_a_failed_request_frees_the_key_for_a_corrected_retry(self):
        bad = self.post_key("sale-3", items=[])
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(IdempotencyRecord.objects.filter(key__endswith=_h("sale-3")).count(), 0)
        self.assertEqual(self.post_key("sale-3").status_code, 201)

    def test_the_same_key_in_another_organisation_is_independent(self):
        self.post_key("shared")
        other_user = _user("idem_other@example.com")
        other = OrganisationService.create_organisation(
            name="Idem Other", owner=other_user, extra={"currency": "NGN", "country": "NG"})
        self.assertEqual(IdempotencyRecord.objects.filter(organisation_id=other.id).count(), 0)

    def test_an_expired_record_is_replaced(self):
        self.post_key("old")
        IdempotencyRecord.objects.filter(key__endswith=_h("old")).update(expires_at=timezone.now() - timezone.timedelta(hours=1))
        self.assertEqual(self.post_key("old").status_code, 201)
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 2)

    def test_payment_retry_is_one_payment(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        body = {"amount": "500", "method": "cash"}
        a = self.api.post(f"{URL}{inv.id}/pay/", body, format="json", HTTP_IDEMPOTENCY_KEY="pay-1")
        b = self.api.post(f"{URL}{inv.id}/pay/", body, format="json", HTTP_IDEMPOTENCY_KEY="pay-1")
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(SalePayment.objects.filter(invoice=inv, amount__gt=0).count(), 1)

    def test_return_retry_is_one_return(self):
        inv = self.sale(amount_paid="2150.00")
        item = inv.items.first()
        body = {"items": [{"sale_item_id": str(item.id), "quantity_returned": "1"}]}
        a = self.api.post(f"{URL}{inv.id}/process_return/", body, format="json", HTTP_IDEMPOTENCY_KEY="ret-1")
        b = self.api.post(f"{URL}{inv.id}/process_return/", body, format="json", HTTP_IDEMPOTENCY_KEY="ret-1")
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        from apps.sales.models import SaleReturn
        self.assertEqual(SaleReturn.objects.filter(invoice=inv).count(), 1)

    def test_void_retry_is_one_void_and_one_request(self):
        inv = self.deferred_1075("500.00", "cash")
        a = self.api.post(f"{URL}{inv.id}/void/", REASON, format="json", HTTP_IDEMPOTENCY_KEY="void-1")
        b = self.api.post(f"{URL}{inv.id}/void/", REASON, format="json", HTTP_IDEMPOTENCY_KEY="void-1")
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(RefundRequest.objects.filter(invoice=inv).count(), 1)
        from apps.accounting.models import JournalEntry
        self.assertEqual(JournalEntry.objects.filter(source_type="invoice_void", source_ref=str(inv.id)).count(), 1)

    def test_deposit_refund_retry_is_one_refund(self):
        inv = self.deferred_1075("500.00", "cash")
        body = {"amount": "100", "method": "cash", **REASON}
        for _ in range(2):
            self.api.post(f"{URL}{inv.id}/refund_deposit/", body, format="json", HTTP_IDEMPOTENCY_KEY="dep-1")
        inv.refresh_from_db()
        self.assertEqual(inv.amount_paid, D("400"))
