"""
F5: the refund audit trail and the store-credit ledger are add-only in the database.
The trigger exists on PostgreSQL only; on SQLite these tests are skipped (the migration is a no-op there).
Run with:  pytest -c pytest_postgres.ini apps/core/test_append_only.py
"""
from datetime import date
from decimal import Decimal

from django.db import IntegrityError, InternalError, connection, transaction
from django.db.utils import DatabaseError
from django.test import TestCase, skipUnlessDBFeature

from apps.accounting.tests import _make_org, _make_user
from apps.customers.models import Customer, StoreCreditMovement
from apps.sales.models import RefundAuditEntry


def _on_postgres():
    return connection.vendor == "postgresql"


class AppendOnlyTriggerTests(TestCase):
    def setUp(self):
        if not _on_postgres():
            self.skipTest("the trigger is PostgreSQL-only")
        self.user = _make_user("ao@example.com")
        self.org = _make_org(self.user, "AO Org")
        self.cust = Customer.objects.create(organisation=self.org, name="Ada", code="C-AO")
        self.move = StoreCreditMovement.objects.create(
            organisation=self.org, customer=self.cust, kind="topup", amount=Decimal("100"),
            balance_after=Decimal("100"), entry_date=date(2026, 3, 1), recorded_by=self.user)
        self.audit = RefundAuditEntry.objects.create(
            organisation=self.org, event="requested", actor=self.user, amount=Decimal("5"))

    def refuses(self, sql, params=()):
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(sql, params)

    def test_raw_update_and_delete_of_a_store_credit_row_are_refused(self):
        self.refuses("UPDATE customers_storecreditmovement SET amount = 1 WHERE id = %s", [self.move.pk])
        self.refuses("DELETE FROM customers_storecreditmovement WHERE id = %s", [self.move.pk])

    def test_queryset_update_of_a_store_credit_row_is_refused(self):
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                StoreCreditMovement.all_objects.filter(pk=self.move.pk).update(amount=Decimal("999"))
        self.move.refresh_from_db()
        self.assertEqual(self.move.amount, Decimal("100.00"))

    def test_raw_update_and_delete_of_a_refund_audit_row_are_refused(self):
        self.refuses("UPDATE sales_refundauditentry SET amount = 1 WHERE id = %s", [self.audit.pk])
        self.refuses("DELETE FROM sales_refundauditentry WHERE id = %s", [self.audit.pk])
        self.refuses("UPDATE sales_refundauditentry SET reason_note = 'x' WHERE id = %s", [self.audit.pk])

    def test_deleting_the_user_still_works_the_link_is_just_cleared(self):
        from apps.authentication.models import User
        other = _make_user("ao2@example.com")
        RefundAuditEntry.objects.filter(pk=self.audit.pk)  # keep the row
        entry = RefundAuditEntry.objects.create(organisation=self.org, event="approved", actor=other)
        other_id = other.pk
        User.objects.filter(pk=other_id).delete()
        entry.refresh_from_db()
        self.assertIsNone(entry.actor_id)
        self.assertEqual(entry.event, "approved")

    def test_adding_rows_is_unaffected(self):
        RefundAuditEntry.objects.create(organisation=self.org, event="approved", actor=self.user)
        StoreCreditMovement.objects.create(
            organisation=self.org, customer=self.cust, kind="spent", amount=Decimal("-10"),
            balance_after=Decimal("90"), entry_date=date(2026, 3, 2))
