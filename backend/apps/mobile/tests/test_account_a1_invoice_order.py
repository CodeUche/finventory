"""The phone lists invoices newest first when it sends ordering=-created_at."""

import json
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.sales.models import Invoice

from .test_build_10_sale_payment import PhoneMoneyBase, SALES


class InvoiceOrderTest(PhoneMoneyBase):
    def make_sale(self):
        r = self.client_.post(SALES, {"warehouse_id": str(self.wh.id), "payment_method": "cash",
                                      "items": [{"product_id": str(self.goods.id), "quantity": "1"}]},
                              format="json", HTTP_IDEMPOTENCY_KEY=self.key())
        self.assertEqual(r.status_code, 201, r.content)
        return json.loads(r.content)["id"]

    def test_ordering_created_at_is_honoured_both_ways_on_the_phone(self):
        ids = [self.make_sale() for _ in range(3)]
        base = timezone.now()
        for n, pk in enumerate(ids):                       # oldest first in time, all on the same day
            Invoice.objects.filter(pk=pk).update(created_at=base + timedelta(minutes=n))
        newest = [r["id"] for r in json.loads(self.client_.get(SALES + "?ordering=-created_at").content)["results"]]
        oldest = [r["id"] for r in json.loads(self.client_.get(SALES + "?ordering=created_at").content)["results"]]
        self.assertEqual(newest, list(reversed(ids)))
        self.assertEqual(oldest, ids)
