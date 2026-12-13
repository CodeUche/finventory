"""
A save the server takes too long to answer is queued on the device and sent again with the same
Idempotency-Key. The money and record creating endpoints must save it once, including when the
second copy arrives while the first is still running.
"""

import threading
import time
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from apps.core.models import IdempotencyRecord
from apps.customers.models import Customer
from apps.sales.test_new_sale_and_invoice import Base, _client, _user
from apps.subscriptions.models import Plan
from apps.subscriptions.services import SubscriptionService
from apps.suppliers.models import Supplier
from apps.tenancy.services import OrganisationService

CUSTOMERS = "/api/v1/customers/"
SUPPLIERS = "/api/v1/suppliers/"


def send(api, url, body, key):
    return api.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)


class ReplayCreatesOnceTests(Base):
    def setUp(self):
        super().setUp()
        # suppliers are a paid module
        SubscriptionService.upgrade_plan(self.org, Plan.objects.get(slug="business"))
        self.org.refresh_from_db()

    def test_a_replayed_supplier_is_created_once(self):
        a = send(self.api, SUPPLIERS, {"name": "Dangote"}, "k-sup")
        b = send(self.api, SUPPLIERS, {"name": "Dangote"}, "k-sup")
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.data, b.data))
        self.assertEqual(a.data["id"], b.data["id"])
        self.assertEqual(Supplier.objects.filter(organisation=self.org).count(), 1)

    def test_a_replayed_credit_payment_is_recorded_once(self):
        from apps.credits.models import CreditTransaction
        url = "/api/v1/credits/record_payment/"
        body = {"customer_id": str(self.customer.id), "amount": "500.00"}
        a = send(self.api, url, body, "k-pay")
        b = send(self.api, url, body, "k-pay")
        self.assertEqual(a.status_code, b.status_code, (a.data, b.data))
        self.assertLess(a.status_code, 300, a.data)
        self.assertEqual(CreditTransaction.objects.filter(organisation=self.org).count(), 1)

    def test_every_opted_in_action_exists(self):
        """A misspelt name would silently leave that save unprotected."""
        from django.urls import get_resolver
        seen = {}
        stack = list(get_resolver().url_patterns)
        while stack:
            p = stack.pop()
            stack += list(getattr(p, "url_patterns", []))
            cls = getattr(getattr(p, "callback", None), "cls", None)
            if cls is not None and getattr(cls, "idempotent_actions", ()):
                seen[cls] = cls.idempotent_actions
        self.assertGreater(len(seen), 20)
        for cls, actions in seen.items():
            for name in actions:
                self.assertTrue(callable(getattr(cls, name, None)), f"{cls.__name__}.{name}")

    def test_without_a_key_nothing_changes(self):
        self.api.post(SUPPLIERS, {"name": "A"}, format="json")
        self.api.post(SUPPLIERS, {"name": "B"}, format="json")
        self.assertEqual(Supplier.objects.filter(organisation=self.org).count(), 2)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_a_refused_save_does_not_use_up_the_key(self):
        self.assertEqual(send(self.api, CUSTOMERS, {}, "k-bad").status_code, 400)
        self.assertEqual(send(self.api, CUSTOMERS, {"name": "Ok", "code": "C9"}, "k-bad").status_code, 201)

    def test_a_replay_days_later_still_finds_the_saved_answer(self):
        """The device may stay offline for days; the key must outlive that."""
        send(self.api, SUPPLIERS, {"name": "Later"}, "k-late")
        rec = IdempotencyRecord.objects.get()
        self.assertGreater(rec.expires_at, timezone.now() + timedelta(days=6))
        self.assertLess(rec.expires_at, timezone.now() + timedelta(days=8))

    def test_the_same_key_from_another_business_is_independent(self):
        send(self.api, SUPPLIERS, {"name": "Mine"}, "k-shared")
        other = _user("other_replay@example.com")
        org = OrganisationService.create_organisation(
            name="Other", owner=other, extra={"currency": "NGN", "country": "NG"})
        SubscriptionService.upgrade_plan(org, Plan.objects.get(slug="business"))
        res = send(_client(other, org), SUPPLIERS, {"name": "Theirs"}, "k-shared")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["name"], "Theirs")


@skipUnless(connection.vendor == "postgresql", "needs real row locks (pytest_postgres.ini)")
class ReplayWhileFirstStillRunningTests(TransactionTestCase):
    serialized_rollback = True

    def _fixture_setup(self):
        # A TransactionTestCase that ran earlier flushed the database and Django rebuilt the
        # content types and permissions. Restoring the saved copy on top of those collides on
        # (app_label, model), so clear them first and let the restore put them back.
        ContentType.objects.all().delete()
        super()._fixture_setup()

    def setUp(self):
        Base.setUp(self)

    def _race(self, target, url, body, key):
        """Hold the first request open inside its transaction, then send the replay."""
        started, release = threading.Event(), threading.Event()
        calls, results = [], {}
        module, name = target
        original = getattr(module, name)

        def slow(view, *args, **kwargs):
            calls.append(1)
            response = original(view, *args, **kwargs)
            started.set()
            release.wait(20)
            return response

        def run(label):
            try:
                results[label] = send(_client(self.user, self.org), url, body, key)
            finally:
                connections.close_all()

        with patch.object(module, name, slow):
            first = threading.Thread(target=run, args=("first",))
            first.start()
            self.assertTrue(started.wait(20), results)
            replay = threading.Thread(target=run, args=("replay",))
            replay.start()
            time.sleep(1.5)
            self.assertTrue(replay.is_alive(), "the replay must wait for the first request")
            release.set()
            first.join(30)
            replay.join(30)
        self.assertEqual(len(calls), 1, "the save ran twice")
        self.assertEqual(results["first"].status_code, 201, results["first"].data)
        self.assertEqual(results["replay"].status_code, 201, results["replay"].data)
        self.assertEqual(str(results["first"].data["id"]), str(results["replay"].data["id"]))

    def test_invoice(self):
        from apps.sales.models import Invoice
        from apps.sales.views import InvoiceViewSet
        body = {
            "customer_id": str(self.customer.id), "warehouse_id": str(self.wh.id), "payment_method": "cash",
            "amount_paid": "2000.00",
            "items": [{"product_id": str(self.goods.id), "quantity": 2, "unit_price": "1000.00"}],
        }
        self._race((InvoiceViewSet, "_create_inner"), "/api/v1/sales/invoices/", body, "race-inv")
        self.assertEqual(Invoice.objects.filter(organisation=self.org).count(), 1)

    def test_a_viewset_that_opted_in(self):
        from apps.customers.views import CustomerViewSet
        self._race((CustomerViewSet, "create"), CUSTOMERS, {"name": "Once", "code": "C7"}, "race-cust")
        self.assertEqual(Customer.objects.filter(organisation=self.org, code="C7").count(), 1)
