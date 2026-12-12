"""A bank reconciliation completes only when it agrees; there is no force option."""

from datetime import date
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.accounting.models import Account, BankReconciliation, BankReconciliationLine, JournalEntry
from apps.core.rls_testing import as_app_role, rls_available
from apps.accounting.services import AccountingService
from apps.accounting.tests import _auth_client, _make_org, _make_user, _upgrade_to_business

D = Decimal
URL = "/api/v1/accounting/reconciliations/"


class ReconRulesBase(TestCase):
    def setUp(self):
        self.user = _make_user("br_owner@example.com")
        self.org = _make_org(self.user, "BR Org")
        _upgrade_to_business(self.org)
        self.api = _auth_client(self.user, self.org)
        self.bank = Account.objects.get(organisation=self.org, code="1002")
        self.other = Account.objects.get(organisation=self.org, code="4001")
        self.n = 0
        self.book("100000", date(2026, 2, 10))          # makes up the opening balance

    def book(self, amount, on):
        """Money in (positive) or out (negative) of the bank account."""
        self.n += 1
        amount = D(amount)
        a, zero = abs(amount), D("0")
        bank = (self.bank, a, zero) if amount > 0 else (self.bank, zero, a)
        other = (self.other, zero, a) if amount > 0 else (self.other, a, zero)
        return AccountingService.post_journal_entry(
            self.org, f"txn {self.n}", on, [bank, other], self.user,
            source_type="test", source_ref=str(self.n))

    def make(self, closing, opening="100000", start=date(2026, 3, 1), end=date(2026, 3, 31)):
        body = {"account": str(self.bank.id), "period_start": str(start), "period_end": str(end),
                "statement_closing_balance": closing}
        if opening is not None:
            body["statement_opening_balance"] = opening
        res = self.api.post(URL, body, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        return res.data["id"]

    def statement(self, rid, *rows):
        csv = "date,description,amount\n" + "".join(f"{d},{n},{a}\n" for d, n, a in rows)
        res = self.api.post(f"{URL}{rid}/import_statement/",
                            {"file": SimpleUploadedFile("s.csv", csv.encode())}, format="multipart")
        self.assertEqual(res.status_code, 201, res.content)

    def tick_all(self, rid):
        self.api.post(f"{URL}{rid}/bulk_set_cleared/", {"all": True, "is_cleared": True}, format="json")

    def complete(self, rid):
        return self.api.post(f"{URL}{rid}/mark_reconciled/", {"force": True}, format="json")

    def assert_refused(self, rid, difference=None):
        res = self.complete(rid)
        self.assertEqual(res.status_code, 400, res.content)
        self.assertFalse(BankReconciliation.objects.get(id=rid).is_reconciled)
        if difference is not None:
            self.assertEqual(res.data["difference"], difference)
        return res

    def assert_completes(self, rid):
        res = self.complete(rid)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.data["is_reconciled"])


class StatementRulesTests(ReconRulesBase):
    ROWS = (("2026-03-05", "Deposit", "50000"), ("2026-03-09", "Rent", "-20000"))

    def setUp(self):
        super().setUp()
        self.book("50000", date(2026, 3, 5))
        self.book("-20000", date(2026, 3, 9))

    def test_everything_matched_completes(self):
        rid = self.make("130000")
        self.statement(rid, *self.ROWS)
        self.tick_all(rid)
        self.assert_completes(rid)

    def test_auto_match_and_confirm_is_a_match(self):
        rid = self.make("130000")
        self.statement(rid, *self.ROWS)
        matches = self.api.post(f"{URL}{rid}/auto_match/", {}, format="json").data["matches"]
        for m in matches:
            self.api.post(f"{URL}{rid}/confirm_match/", {"match_id": m["id"], "action": "confirm"}, format="json")
        self.assert_completes(rid)

    def test_unmatched_777_with_closing_130000_is_refused(self):
        rid = self.make("130000")
        self.statement(rid, *self.ROWS, ("2026-03-20", "Mystery", "777"))
        self.tick_all(rid)
        res = self.assert_refused(rid, "-777.00")
        self.assertEqual([l["amount"] for l in res.data["offending_lines"]], ["777.00"])

    def test_unmatched_777_with_closing_130777_is_refused_then_recorded_completes(self):
        rid = self.make("130777")
        self.statement(rid, *self.ROWS, ("2026-03-20", "Mystery", "777"))
        self.tick_all(rid)
        res = self.assert_refused(rid, "777.00")
        self.assertEqual(len(res.data["offending_lines"]), 1)
        self.book("777", date(2026, 3, 20))
        self.assert_completes(rid)

    def test_one_book_entry_cannot_cover_two_statement_lines(self):
        rid = self.make("180000")
        self.statement(rid, *self.ROWS, ("2026-03-06", "Deposit again", "50000"))
        self.tick_all(rid)
        res = self.assert_refused(rid)
        self.assertEqual(len(res.data["offending_lines"]), 1)

    def test_hand_added_line_must_be_matched_too(self):
        rid = self.make("130000")
        self.api.post(f"{URL}{rid}/add_line/", {
            "description": "typed", "transaction_date": "2026-03-20", "amount": "777"}, format="json")
        self.assert_refused(rid)

    def test_unpresented_payment_completes(self):
        self.book("-5000", date(2026, 3, 28))          # book 125,000; statement 130,000
        rid = self.make("130000")
        self.statement(rid, *self.ROWS)
        self.tick_all(rid)
        check = self.api.post(f"{URL}{rid}/balance_check/", {}, format="json").data
        self.assertEqual(
            (check["book_balance"], check["outstanding_payments"], check["adjusted_book_balance"]),
            ("125000.00", "5000.00", "130000.00"))
        self.assert_completes(rid)

    def test_ledger_only_ticking_unticked_ledger_lines_are_fine(self):
        self.book("-5000", date(2026, 3, 28))
        rid = self.make("130000")
        self.api.post(f"{URL}{rid}/populate_from_ledger/", {}, format="json")
        lines = BankReconciliationLine.objects.filter(reconciliation_id=rid)
        self.assert_refused(rid)                        # nothing ticked: all three outstanding
        ids = [str(l.id) for l in lines if l.amount != D("-5000")]
        self.api.post(f"{URL}{rid}/bulk_set_cleared/", {"line_ids": ids, "is_cleared": True}, format="json")
        self.assert_completes(rid)

    def test_difference_under_one_kobo_passes_one_kobo_does_not(self):
        rid = self.make("130000.01")
        self.api.post(f"{URL}{rid}/populate_from_ledger/", {}, format="json")
        self.tick_all(rid)
        self.assert_refused(rid, "0.01")


class CarryForwardTests(ReconRulesBase):
    def setUp(self):
        super().setUp()
        self.book("50000", date(2026, 3, 5))
        self.book("-5000", date(2026, 3, 28))          # unpresented in March
        self.march = self.make("150000")
        self.statement(self.march, ("2026-03-05", "Deposit", "50000"))
        self.tick_all(self.march)
        self.assert_completes(self.march)

    def april(self, closing):
        return self.make(closing, opening="999", start=date(2026, 4, 1), end=date(2026, 4, 30))

    def test_opening_is_carried_and_the_old_item_stays_outstanding(self):
        rid = self.april("160000")
        self.book("10000", date(2026, 4, 3))
        self.statement(rid, ("2026-04-03", "Deposit", "10000"))
        self.tick_all(rid)
        check = self.api.post(f"{URL}{rid}/balance_check/", {}, format="json").data
        self.assertEqual(check["opening_balance"], "150000.00")
        self.assertEqual(check["outstanding_payments"], "5000.00")
        self.assert_completes(rid)

    def test_old_item_presented_later_is_matched(self):
        rid = self.april("145000")
        self.statement(rid, ("2026-04-02", "Cheque", "-5000"))
        self.tick_all(rid)
        self.assert_completes(rid)

    def test_an_entry_already_reconciled_cannot_be_matched_again(self):
        rid = self.april("200000")
        self.statement(rid, ("2026-04-02", "Deposit again", "50000"))
        self.tick_all(rid)
        res = self.assert_refused(rid)
        self.assertEqual(len(res.data["offending_lines"]), 1)

    def test_a_back_dated_entry_posted_after_sign_off_is_outstanding(self):
        self.book("-40", date(2026, 3, 15))
        rid = self.april("150000")
        check = self.api.post(f"{URL}{rid}/balance_check/", {}, format="json").data
        self.assertEqual(check["outstanding_payments"], "5040.00")
        self.assertTrue(check["ok"], check["problems"])

    def test_completed_reconciliation_cannot_be_edited(self):
        res = self.api.patch(f"{URL}{self.march}/", {"statement_closing_balance": "1"}, format="json")
        self.assertEqual(res.status_code, 400)


class FirstReconciliationTests(ReconRulesBase):
    def test_opening_balance_is_required(self):
        rid = self.make("100000", opening=None)
        self.assert_refused(rid)
        self.api.patch(f"{URL}{rid}/", {"statement_opening_balance": "100000"}, format="json")
        self.assert_completes(rid)

    def test_earlier_unpresented_item_is_identified_with_load_earlier(self):
        self.book("-5000", date(2026, 2, 27))          # books 95,000, bank opened at 100,000
        rid = self.make("100000")
        self.assert_refused(rid)
        self.api.post(f"{URL}{rid}/populate_from_ledger/", {"include_earlier": True}, format="json")
        ids = [str(l.id) for l in BankReconciliationLine.objects.filter(reconciliation_id=rid)
               if l.amount != D("-5000")]
        self.api.post(f"{URL}{rid}/bulk_set_cleared/", {"line_ids": ids, "is_cleared": True}, format="json")
        self.assert_completes(rid)

    def test_wrong_typed_opening_is_refused(self):
        rid = self.make("99000", opening="99000")
        self.assert_refused(rid, "-1000.00")

    def test_posting_confirmed_lines_records_the_match(self):
        rid = self.make("100777")
        self.statement(rid, ("2026-03-20", "Customer transfer", "777"))
        line = BankReconciliationLine.objects.get(reconciliation_id=rid)
        match = self.api.post(f"{URL}{rid}/auto_match/", {}, format="json").data["matches"][0]
        self.api.post(f"{URL}{rid}/confirm_match/", {"match_id": match["id"], "action": "confirm"}, format="json")
        res = self.api.post(f"{URL}{rid}/post_confirmed_gl/", {}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(JournalEntry.objects.filter(source_type="bank_recon", source_ref=str(line.id)).exists())
        self.assert_completes(rid)


class ReconTenantIsolationTests(ReconRulesBase):
    def test_another_organisation_cannot_check_complete_or_edit(self):
        rid = self.make("100000")
        intruder = _make_user("br_intruder@example.com")
        other = _make_org(intruder, "Intruder Org")
        _upgrade_to_business(other)
        api = _auth_client(intruder, other)
        for method, path, body in (
            ("post", "balance_check/", {}), ("post", "mark_reconciled/", {}),
            ("patch", "", {"statement_opening_balance": "1"}),
        ):
            res = getattr(api, method)(f"{URL}{rid}/{path}", body, format="json")
            self.assertEqual(res.status_code, 404, path)
        self.assertEqual(
            BankReconciliation.objects.get(id=rid).statement_opening_balance, D("100000"))


@pytest.mark.skipif(not rls_available(), reason="Row-level security needs PostgreSQL")
class RestrictedRoleReconTests(ReconRulesBase):
    def test_match_check_and_complete_under_the_restricted_role(self):
        self.book("50000", date(2026, 3, 5))
        rid = self.make("150000")
        self.statement(rid, ("2026-03-05", "Deposit", "50000"))
        self.tick_all(rid)
        with as_app_role():
            self.assert_completes(rid)
