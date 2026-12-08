"""
Signed provider webhooks under the restricted database role.

A provider calls with no tenant, so under ``audity_app`` the merchant's gateway
settings were invisible and every genuine payment was answered "unverified".
These send properly signed bodies through the real URL, end to end.

PostgreSQL only (SQLite has no row-level security).
"""

import hashlib
import hmac
import json
import unittest
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings, tag
from rest_framework.test import APIClient

from apps.authentication.models import User
from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role, rls_available
from apps.customers.models import Customer
from apps.inventory.models import Product, Warehouse
from apps.inventory.services import InventoryService
from apps.payments.models import PaymentEventLog, PaymentGatewayConfig, PaymentLink
from apps.sales.models import SalePayment
from apps.sales.services import SaleService
from apps.subscriptions.models import PaymentHistory, Plan, Subscription
from apps.tenancy.services import OrganisationService


class Merchant:
    def __init__(self, name):
        self.secret = f"sk_{name}_{uuid.uuid4().hex}"
        user = User.objects.create_user(
            email=f"{name}_{uuid.uuid4().hex[:6]}@example.com", password="TestPass123!",
            first_name="M", last_name=name, is_verified=True,
        )
        self.user = user
        self.org = OrganisationService.create_organisation(
            name=f"Hook {name}", owner=user, extra={"currency": "NGN", "country": "NG"},
        )
        warehouse = Warehouse.objects.create(organisation=self.org, name="Main", is_default=True)
        product = Product.objects.create(
            organisation=self.org, sku=f"P-{name}", name="Widget",
            cost_price=Decimal("400"), selling_price=Decimal("1000"),
        )
        InventoryService.record_movement(
            organisation=self.org, product=product, warehouse=warehouse, quantity=Decimal("10"),
            movement_type="opening", unit_cost=Decimal("400"), reference="seed", created_by=user,
        )
        customer = Customer.objects.create(organisation=self.org, code="C1", name="Ada Buyer")
        self.invoice = SaleService.create_sale(
            organisation=self.org, created_by=user, customer=customer, warehouse=warehouse,
            items=[{"product_id": str(product.id), "quantity": 2, "unit_price": Decimal("1000"),
                    "tax_rate": Decimal("0")}],
            payment_method="credit",
        )
        self.links = {}
        for provider in ("paystack", "monnify"):
            PaymentGatewayConfig.objects.create(
                organisation=self.org, provider=provider, secret_key=self.secret, is_active=True,
            )
            self.links[provider] = PaymentLink.objects.create(
                organisation=self.org, invoice=self.invoice, provider=provider,
                payment_reference=f"REF-{name}-{provider}", amount=Decimal("2000"),
                link_url="https://example.com/pay",
            )


def paystack_body(reference, org=None, event_id=555001):
    data = {"id": event_id, "reference": reference, "amount": 200000, "channel": "card", "currency": "NGN"}
    if org:
        data["metadata"] = {"org_id": str(org.id)}
    return {"event": "charge.success", "data": data}


def monnify_body(reference, org=None, txn="MNFY-1"):
    data = {"transactionReference": txn, "paymentReference": reference, "amountPaid": "2000.00",
            "paymentMethod": "ACCOUNT_TRANSFER", "currency": "NGN"}
    if org:
        data["metaData"] = {"org_id": str(org.id)}
    return {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": data}


HEADERS = {"paystack": "HTTP_X_PAYSTACK_SIGNATURE", "monnify": "HTTP_MONNIFY_SIGNATURE"}
BODIES = {"paystack": paystack_body, "monnify": monnify_body}


def send(provider, body, secret):
    raw = json.dumps(body).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha512).hexdigest()
    return APIClient().post(
        f"/api/v1/payments/webhook/{provider}/", raw, content_type="application/json",
        **{HEADERS[provider]: sig},
    )


@unittest.skipUnless(rls_available(), "PostgreSQL required: SQLite has no row-level security")
@tag("rls")
@override_settings(PAYSTACK_SECRET_KEY="sk_platform_test")
class SignedMerchantWebhooks(TestCase):
    def setUp(self):
        cache.clear()
        self.a = Merchant("alpha")
        self.b = Merchant("bravo")
        _set_org(SENTINEL)

    def tearDown(self):
        _set_org(SENTINEL)

    def payments(self, merchant):
        _set_org(SENTINEL)  # owner connection: sees everything
        return list(SalePayment.objects.filter(invoice=merchant.invoice))

    def assert_untouched(self, *merchants):
        for m in merchants:
            self.assertEqual(self.payments(m), [])
            m.invoice.refresh_from_db()
            self.assertEqual(m.invoice.amount_due, Decimal("2000"))

    def check_recorded_once(self, provider, hint):
        reference = f"REF-alpha-{provider}"
        body = BODIES[provider](reference, self.a.org if hint else None)
        with as_app_role():
            first = send(provider, body, self.a.secret)
            replay = send(provider, body, self.a.secret)
        self.assertEqual((first.status_code, first.data), (200, {"status": "settled"}))
        self.assertEqual((replay.status_code, replay.data), (200, {"status": "duplicate"}))
        paid = self.payments(self.a)
        self.assertEqual([p.amount for p in paid], [Decimal("2000")])
        self.assertEqual(paid[0].organisation_id, self.a.org.id)
        self.a.invoice.refresh_from_db()
        self.assertEqual(self.a.invoice.amount_due, Decimal("0"))
        self.assertEqual(self.a.invoice.status, "paid")
        self.assertEqual(PaymentEventLog.objects.count(), 1)
        self.assert_untouched(self.b)

    def test_paystack_with_org_hint(self):
        self.check_recorded_once("paystack", hint=True)

    def test_paystack_without_org_hint(self):
        self.check_recorded_once("paystack", hint=False)

    def test_monnify_with_org_hint(self):
        self.check_recorded_once("monnify", hint=True)

    def test_monnify_without_org_hint(self):
        self.check_recorded_once("monnify", hint=False)

    def test_a_signature_from_a_never_records_against_b(self):
        for provider in ("paystack", "monnify"):
            ref_b = f"REF-bravo-{provider}"
            with as_app_role():
                hinted = send(provider, BODIES[provider](ref_b, self.b.org), self.a.secret)
                unhinted = send(provider, BODIES[provider](ref_b), self.a.secret)
                claims_a = send(provider, BODIES[provider](ref_b, self.a.org), self.a.secret)
            self.assertEqual(hinted.status_code, 400, hinted.data)
            self.assertIn("needs review", unhinted.data["status"])
            self.assertIn(claims_a.data["status"], ("duplicate",))
        self.assert_untouched(self.a, self.b)
        _set_org(SENTINEL)
        self.assertEqual(set(PaymentEventLog.objects.values_list("organisation_id", flat=True)), {self.a.org.id})

    def test_bad_signature_is_recorded_nowhere(self):
        for provider in ("paystack", "monnify"):
            for hint in (self.a.org, None):
                with as_app_role():
                    res = send(provider, BODIES[provider](f"REF-alpha-{provider}", hint), "wrong-secret")
                self.assertEqual((res.status_code, res.data), (400, {"status": "unverified"}))
        self.assert_untouched(self.a, self.b)
        self.assertEqual(PaymentEventLog.objects.count(), 0)

    def test_a_junk_org_hint_is_just_unverified(self):
        body = paystack_body("REF-alpha-paystack")
        body["data"]["metadata"] = {"org_id": "not-a-uuid"}
        with as_app_role():
            res = send("paystack", body, self.a.secret)
        self.assertEqual(res.status_code, 400)
        self.assert_untouched(self.a)

    def test_the_connection_is_left_untenanted(self):
        with as_app_role():
            send("paystack", paystack_body("REF-alpha-paystack"), self.a.secret)
            with connection.cursor() as cur:
                cur.execute("SELECT current_setting('app.current_org_id', TRUE)")
                self.assertEqual(cur.fetchone()[0], SENTINEL)

    def test_the_lookup_gives_organisation_ids_only(self):
        with as_app_role(), connection.cursor() as cur:
            _set_org(SENTINEL)
            cur.execute("SELECT * FROM public.app_tenant_lookup('gateway_provider', 'paystack')")
            self.assertEqual([c.name for c in cur.description], ["app_tenant_lookup"])
            self.assertEqual({str(r[0]) for r in cur.fetchall()}, {str(self.a.org.id), str(self.b.org.id)})
            cur.execute("SELECT * FROM public.app_tenant_lookup('nonsense', 'paystack')")
            self.assertEqual(cur.fetchall(), [])
            cur.execute("SELECT count(*) FROM payments_paymentgatewayconfig")
            self.assertEqual(cur.fetchone()[0], 0)


@unittest.skipUnless(rls_available(), "PostgreSQL required: SQLite has no row-level security")
@tag("rls")
@override_settings(PAYSTACK_SECRET_KEY="sk_platform_test")
class PlatformBillingWebhooks(TestCase):
    """Audity's own Paystack account: subscription charges and refunds."""

    def setUp(self):
        cache.clear()
        self.a = Merchant("alpha")
        self.plan = Plan.objects.get(slug="business")
        self.a.org.refresh_from_db()
        self.payment = PaymentHistory.objects.create(
            kind=PaymentHistory.Kind.SUBSCRIPTION, organisation=self.a.org,
            subscription=self.a.org.subscription, expected_amount=self.plan.price,
            amount=self.plan.price, status=PaymentHistory.Status.PENDING,
            provider_payment_id="SUB-RLS-1", description="pending",
        )
        _set_org(SENTINEL)

    def tearDown(self):
        _set_org(SENTINEL)

    def _verify_reply(self):
        reply = {"status": True, "data": {
            "status": "success", "amount": int(self.plan.price * 100),
            "metadata": {"org_id": str(self.a.org.id), "plan_id": str(self.plan.id)},
        }}
        response = unittest.mock.MagicMock()
        response.json.return_value = reply
        return response

    def test_a_subscription_charge_activates_the_plan_and_refund_is_recorded(self):
        charge = {"event": "charge.success",
                  "data": {"reference": "SUB-RLS-1", "metadata": {"payment_kind": "subscription"}}}
        refund = {"event": "refund.processed",
                  "data": {"transaction": {"reference": "SUB-RLS-1"}, "amount": int(self.plan.price * 100)}}
        with patch("apps.subscriptions.payment_engine.requests.get", return_value=self._verify_reply()):
            with as_app_role():
                res = send("paystack", charge, "sk_platform_test")
        self.assertEqual(res.data, {"status": "subscription"})
        _set_org(SENTINEL)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentHistory.Status.SUCCEEDED)
        sub = Subscription.objects.get(pk=self.payment.subscription_id)
        self.assertEqual((sub.status, sub.plan_id), (Subscription.Status.ACTIVE, self.plan.id))

        with as_app_role():
            res = send("paystack", refund, "sk_platform_test")
        self.assertEqual(res.data, {"status": "refund_processed"})
        _set_org(SENTINEL)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentHistory.Status.REFUNDED)


@unittest.skipUnless(rls_available(), "PostgreSQL required: SQLite has no row-level security")
@tag("rls")
class EventIdsBelongToOneBusiness(TestCase):
    """Event ids are chosen by whoever signs the body, so A must not be able to
    use up an id that B's provider will send later."""

    def setUp(self):
        cache.clear()
        self.a = Merchant("alpha")
        self.b = Merchant("bravo")
        _set_org(SENTINEL)

    def _paid(self, merchant):
        _set_org(str(merchant.org.id))
        merchant.invoice.refresh_from_db()
        paid = merchant.invoice.amount_paid
        _set_org(SENTINEL)
        return paid

    def test_a_cannot_block_bs_real_payment_and_replays_are_still_ignored(self):
        for provider, same_id in (("paystack", {"event_id": 777}), ("monnify", {"txn": "MNFY-777"})):
            with self.subTest(provider=provider):
                before = self._paid(self.b)
                made_up = BODIES[provider]("NOT-A-REAL-REF", self.a.org, **same_id)
                real = BODIES[provider](f"REF-bravo-{provider}", self.b.org, **same_id)
                with as_app_role():
                    first = send(provider, made_up, self.a.secret)
                    genuine = send(provider, real, self.b.secret)
                    replay = send(provider, real, self.b.secret)
                self.assertEqual(first.status_code, 200, first.data)
                self.assertNotEqual(genuine.data["status"], "duplicate")
                self.assertEqual(replay.data["status"], "duplicate")
                if provider == "paystack":
                    self.assertEqual(before, Decimal("0"))
                    self.assertEqual(self._paid(self.b), Decimal("2000.00"))
