"""A payment event id is only unique within one business (runs on SQLite too)."""

from decimal import Decimal
from types import SimpleNamespace

from django.test import TestCase

from apps.authentication.models import User
from apps.payments.models import PaymentEventLog
from apps.payments.services import PaymentService
from apps.tenancy.models import Organisation


def _org(name):
    owner = User.objects.create_user(email=f"{name}@example.com", password="TestPass123!")
    return Organisation.objects.create(name=name, slug=name, owner=owner)


def _event():
    return SimpleNamespace(event_id="evt-1", reference="nothing", status="success",
                           amount=Decimal("100.00"), raw={}, succeeded=True)


class EventIdScope(TestCase):
    def test_same_id_in_two_businesses_is_two_events_and_a_replay_is_one(self):
        a, b = _org("ev-a"), _org("ev-b")
        self.assertNotEqual(PaymentService.settle(a, "paystack", _event()), "duplicate")
        self.assertNotEqual(PaymentService.settle(b, "paystack", _event()), "duplicate")
        self.assertEqual(PaymentService.settle(b, "paystack", _event()), "duplicate")
        self.assertEqual(PaymentEventLog.objects.filter(organisation=b).count(), 1)
