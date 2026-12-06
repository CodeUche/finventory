"""
Work package D: tax customers withhold, cheques and undeposited funds, card /
gateway clearing and settlement, and the daily control checks.

The accountant's worked examples (ruling-accountant.md, sections 5 and 8) are
turned into tests exactly as written. VAT 7.5%; invoice 2,150 = 2,000 + 150 VAT.
Accounts are read through the organisation's own mapping roles, never by code.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from apps.accounting import foundation_accounts as fa
from apps.accounting.models import JournalEntry, JournalLine
from apps.accounting.services import AccountingService, AccountMappingService
from apps.authentication.models import User
from apps.sales import cash_handling, ledger, withholding
from apps.sales.cash_models import SaleWithholding
from apps.sales.models import Invoice, SalePayment
from apps.sales.test_new_sale_and_invoice import D, URL, _client, _user
from apps.sales.test_sales_ledger import LedgerBase
from apps.tax.models import WHTRate
from apps.tenancy.models import Membership
from apps.tenancy.services import OrganisationService

Z = D("0")
WHT_URL = "/api/v1/sales/withholding/"
CHQ_URL = "/api/v1/sales/cheques/"
GW_URL = "/api/v1/payments/gateway-settlements/"


class CashBase(LedgerBase):
    """LedgerBase plus readers for the 0.4.3 accounts."""

    ROLE_ACCOUNTS = {
        "wht": lambda org: fa.wht_receivable_account(org),
        "undep": lambda org: fa.undeposited_funds_account(org),
        "clearing": lambda org: fa.gateway_clearing_account(org),
        "fees": lambda org: fa.gateway_fees_account(org),
        "tax_payable": lambda org: fa.income_tax_payable_account(org),
        "bank_charges": lambda org: AccountMappingService.resolve(org, "bank_charges_account"),
    }

    def acct(self, role):
        if role in self.ROLE_ACCOUNTS:
            return self.ROLE_ACCOUNTS[role](self.org)
        return super().acct(role)

    def entry_lines(self, entry):
        out = {}
        roles = ("cash", "bank", "ar", "deposits", "vat", "revenue", "cogs", "inventory",
                 "wht", "undep", "clearing", "fees", "tax_payable", "bank_charges")
        for ln in entry.lines.all():
            for role in roles:
                if self.acct(role).id == ln.account_id:
                    d, c = out.get(role, (Z, Z))
                    out[role] = (d + ln.debit, c + ln.credit)
        return out

    def one_entry(self, source_type, source_ref):
        found = self.entries(source_type, source_ref)
        self.assertEqual(len(found), 1, f"{source_type} {source_ref}: {len(found)} entries")
        return found[0]

    def receipt(self, payment_id):
        """The receipt entry of a payment (credit-method invoices keep the older entry type)."""
        found = [e for st in ("sale_receipt", "credit_payment") for e in self.entries(st, payment_id)]
        self.assertEqual(len(found), 1, f"receipt entries for {payment_id}: {len(found)}")
        return found[0]

    def credit_invoice(self):
        """2,150 owed, nothing paid."""
        return self.sale(payment_method="credit", amount_paid="0")

    def pay_with(self, inv, amount, method="bank_transfer", **extra):
        res = self.api.post(f"{URL}{inv.id}/pay/", {"amount": str(amount), "method": method, **extra}, format="json")
        inv.refresh_from_db()
        return res

    def staff_client(self, role, module_access="write"):
        from apps.tenancy.models import ModulePermission
        user = _user(f"{role}_{User.objects.count()}@example.com")
        m = Membership.objects.create(user=user, organisation=self.org, role=role, is_active=True)
        if module_access:
            ModulePermission.objects.create(membership=m, module="sales", access_level=module_access)
        return _client(user, self.org)

    def other_org_client(self):
        user = _user(f"other_{User.objects.count()}@example.com")
        org = OrganisationService.create_organisation(
            name="Other Org", owner=user, extra={"currency": "NGN", "country": "NG"})
        return _client(user, org), org


# ─────────────────────────────────────────────────────────────────────────────
class WhtOnSalesAccountantExampleTests(CashBase):
    """Ruling section 5, as written."""

    def test_invoice_2150_customer_withholds_10_percent_tax_200_cash_1950(self):
        inv = self.credit_invoice()
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, D("2150"))
        res = self.pay_with(inv, "2150.00", wht_rate_percent="10")
        self.assertEqual(res.status_code, 201, res.data)
        pay = inv.payments.get()
        self.assertEqual((pay.amount, pay.wht_amount, pay.cash_received), (D("2150"), D("200"), D("1950")))
        # DR Bank 1,950, DR 1470 WHT Receivable 200, CR AR 2,150
        e = self.receipt(pay.id)
        self.assertEqual(self.entry_lines(e), {
            "bank": (D("1950"), Z), "wht": (D("200"), Z), "ar": (Z, D("2150"))})
        # the invoice shows settled at the gross; the customer owes nothing
        self.assertEqual((inv.status, inv.amount_paid, inv.amount_due), ("paid", D("2150"), Z))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, Z)
        self.assertEqual(self.gl("ar"), Z)
        # bank reconciliation matches the NET
        self.assertEqual(self.gl("bank"), D("1950"))
        self.assertEqual(self.gl("wht"), D("200"))
        self.assert_all_balanced()

    def test_the_old_wrong_answer_215_is_not_produced(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_percent="10")
        self.assertNotEqual(inv.payments.get().wht_amount, D("215"))

    def test_cash_sale_at_the_till_with_no_invoice_credits_revenue_and_vat_as_normal(self):
        inv = self.sale(amount_paid="2150.00", payment_method="bank_transfer", wht_rate_percent="10")
        e = self.one_entry("sale", inv.id)
        lines = self.entry_lines(e)
        self.assertEqual(lines["bank"], (D("1950"), Z))
        self.assertEqual(lines["wht"], (D("200"), Z))
        self.assertEqual(lines["revenue"], (Z, D("2000")))
        self.assertEqual(lines["vat"], (Z, D("150")))
        self.assertNotIn("ar", lines)
        self.assertEqual(SaleWithholding.objects.get(invoice=inv).amount, D("200"))
        self.assert_all_balanced()

    def test_part_payment_uses_the_ex_vat_share(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "1075.00", wht_rate_percent="10")      # half of 2,150 -> base 1,000
        w = SaleWithholding.objects.get(invoice=inv)
        self.assertEqual((w.base_amount, w.amount), (D("1000"), D("100")))
        self.assertEqual(inv.payments.get().cash_received, D("975"))
        self.assertEqual(inv.status, "partially_paid")

    def test_rate_comes_from_the_rate_list_not_from_code(self):
        rate = WHTRate.objects.create(organisation=self.org, transaction_type="Test supply", company_rate=D("5"), individual_rate=D("5"))
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_id=str(rate.id))
        self.assertEqual(inv.payments.get().wht_amount, D("100"))          # 5% of 2,000
        rate.company_rate = D("2")
        rate.save()
        inv2 = self.credit_invoice()
        self.pay_with(inv2, "2150.00", wht_rate_id=str(rate.id))
        self.assertEqual(inv2.payments.get().wht_amount, D("40"))          # the list changed, the answer followed

    def test_another_organisations_rate_is_refused(self):
        _client_b, org_b = self.other_org_client()
        foreign = WHTRate.objects.create(organisation=org_b, transaction_type="B only", company_rate=D("10"), individual_rate=D("10"))
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_rate_id=str(foreign.id))
        self.assertEqual(res.status_code, 422)
        self.assertEqual(inv.payments.count(), 0)

    def test_entered_amount_that_differs_warns_but_is_kept(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount="215.00", wht_certificate_reference="CN-T1")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIn("wht_warning", res.data)
        self.assertIn("200.00", res.data["wht_warning"])
        w = SaleWithholding.objects.get(invoice=inv)
        self.assertEqual((w.amount, w.proposed_amount), (D("215"), D("200")))
        self.assertEqual(inv.payments.get().cash_received, D("1935"))
        self.assert_all_balanced()

    def test_matching_entered_amount_gives_no_warning(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "2150.00", wht_rate_percent="10", wht_amount="200.00")
        self.assertNotIn("wht_warning", res.data)

    def test_tax_withheld_cannot_exceed_the_payment(self):
        inv = self.credit_invoice()
        res = self.pay_with(inv, "100.00", wht_amount="150.00")
        self.assertEqual(res.status_code, 422)
        self.assertEqual(inv.payments.count(), 0)

    def test_no_withholding_fields_means_the_old_plain_receipt(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00")
        e = self.receipt(inv.payments.get().id)
        self.assertEqual(self.entry_lines(e), {"bank": (D("2150"), Z), "ar": (Z, D("2150"))})
        self.assertFalse(SaleWithholding.objects.exists())

    def test_proposal_endpoint(self):
        inv = self.credit_invoice()
        res = self.api.get(f"{WHT_URL}proposal/", {"invoice": str(inv.id), "amount": "2150", "rate_percent": "10", "entered_amount": "215"})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["base_amount"], res.data["proposed_amount"], res.data["cash_to_receive"]),
                         ("2000.00", "200.00", "1950.00"))
        self.assertIn("not 215.00", res.data["warning"])
        ok = self.api.get(f"{WHT_URL}proposal/", {"invoice": str(inv.id), "amount": "2150", "rate_percent": "10", "entered_amount": "200"})
        self.assertEqual(ok.data["warning"], "")

    def test_proposal_for_another_organisations_invoice_is_404(self):
        inv = self.credit_invoice()
        client_b, _ = self.other_org_client()
        res = client_b.get(f"{WHT_URL}proposal/", {"invoice": str(inv.id), "amount": "100", "rate_percent": "10"})
        self.assertEqual(res.status_code, 404)

    def test_old_vat_inclusive_wht_transaction_is_no_longer_created(self):
        from apps.tax.models import WHTTransaction
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_percent="10")
        self.assertEqual(WHTTransaction.objects.filter(organisation=self.org).count(), 0)


class WhtCertificateTests(CashBase):
    def setUp(self):
        super().setUp()
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_percent="10")
        self.inv = inv
        self.w = SaleWithholding.objects.get(invoice=inv)

    def test_new_withholding_is_flagged_credit_note_outstanding(self):
        res = self.api.get(WHT_URL)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["outstanding_count"], 1)
        self.assertEqual(res.data["outstanding_total"], "200.0000")
        row = res.data["results"][0]
        self.assertTrue(row["credit_note_outstanding"])
        self.assertEqual((row["rate_percent"], row["amount"], row["base_amount"]), ("10.00", "200.0000", "2000.0000"))

    def test_certificate_arrives_dr_income_tax_payable_cr_wht_receivable(self):
        res = self.api.post(f"{WHT_URL}{self.w.id}/support/", {
            "certificate_reference": "CN-2026-0042", "certificate_date": "2026-11-20", "payer_tin": "12345678-0001"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.w.refresh_from_db()
        self.assertEqual((self.w.status, self.w.certificate_reference, self.w.payer_tin),
                         ("supported", "CN-2026-0042", "12345678-0001"))
        self.assertEqual(str(self.w.certificate_date), "2026-11-20")
        e = self.one_entry("wht_supported", self.w.id)
        self.assertEqual(self.entry_lines(e), {"tax_payable": (D("200"), Z), "wht": (Z, D("200"))})
        self.assertEqual(self.gl("wht"), Z)
        self.assertEqual(self.api.get(WHT_URL).data["outstanding_count"], 0)

    def test_certificate_needs_a_reference_and_cannot_be_used_twice(self):
        self.assertEqual(self.api.post(f"{WHT_URL}{self.w.id}/support/", {}, format="json").status_code, 422)
        ok = self.api.post(f"{WHT_URL}{self.w.id}/support/", {"certificate_reference": "X1"}, format="json")
        self.assertEqual(ok.status_code, 200)
        again = self.api.post(f"{WHT_URL}{self.w.id}/support/", {"certificate_reference": "X1"}, format="json")
        self.assertEqual(again.status_code, 422)
        self.assertEqual(len(self.entries("wht_supported")), 1)

    def test_write_off_too_early_is_refused(self):
        res = self.api.post(f"{WHT_URL}{self.w.id}/write-off/", {"reason": "customer never sent it"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("12 months", res.data["error"])
        self.assertEqual(self.entries("wht_written_off"), [])

    def test_write_off_after_the_period_dr_tax_expense_cr_wht_receivable(self):
        late = timezone.localdate() + timedelta(days=366)
        withholding.write_off(self.w, self.user, "customer never sent it", today=late)
        self.w.refresh_from_db()
        self.assertEqual((self.w.status, self.w.write_off_reason), ("written_off", "customer never sent it"))
        e = self.one_entry("wht_written_off", self.w.id)
        lines = {l.account.name: (l.debit, l.credit) for l in e.lines.select_related("account")}
        self.assertEqual(lines[self.acct("wht").name], (Z, D("200")))
        expense = [l for l in e.lines.select_related("account") if l.debit == D("200")][0].account
        self.assertEqual(expense.account_type, "expense")
        self.assertIn("tax expense", expense.name.lower())
        self.assertEqual(self.gl("wht"), Z)

    def test_write_off_period_is_a_setting_not_code(self):
        late = timezone.localdate() + timedelta(days=100)
        with self.assertRaises(ValueError):
            withholding.write_off(self.w, self.user, "never came", today=late)
        with override_settings(SALES_WHT_WRITE_OFF_MONTHS=3):
            withholding.write_off(self.w, self.user, "never came", today=late)

    def test_write_off_needs_a_reason(self):
        late = timezone.localdate() + timedelta(days=400)
        with self.assertRaises(ValueError):
            withholding.write_off(self.w, self.user, "  ", today=late)

    def test_write_off_is_manager_only_and_staff_get_403(self):
        staff = self.staff_client("staff")
        self.assertEqual(staff.post(f"{WHT_URL}{self.w.id}/write-off/", {"reason": "x" * 10}, format="json").status_code, 403)
        accountant = self.staff_client("accountant")
        self.assertEqual(accountant.post(f"{WHT_URL}{self.w.id}/write-off/", {"reason": "x" * 10}, format="json").status_code, 403)

    def test_marking_supported_needs_accountant_and_staff_get_403(self):
        staff = self.staff_client("staff")
        self.assertEqual(staff.post(f"{WHT_URL}{self.w.id}/support/", {"certificate_reference": "X"}, format="json").status_code, 403)
        accountant = self.staff_client("accountant")
        self.assertEqual(accountant.post(f"{WHT_URL}{self.w.id}/support/", {"certificate_reference": "X"}, format="json").status_code, 200)

    def test_other_organisation_cannot_read_or_change_it(self):
        client_b, _ = self.other_org_client()
        self.assertEqual(client_b.get(WHT_URL).data["results"], [])
        self.assertEqual(client_b.post(f"{WHT_URL}{self.w.id}/support/", {"certificate_reference": "X"}, format="json").status_code, 404)
        self.assertEqual(client_b.post(f"{WHT_URL}{self.w.id}/write-off/", {"reason": "x" * 10}, format="json").status_code, 404)
        self.w.refresh_from_db()
        self.assertEqual(self.w.status, "outstanding")

    def test_unauthenticated_is_refused(self):
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(WHT_URL).status_code, (401, 403))

    def test_period_lock_blocks_the_certificate_step(self):
        from apps.accounting.models import FinancialPeriod
        today = date.today()
        FinancialPeriod.objects.create(organisation=self.org, year=today.year, month=today.month, is_locked=True)
        res = self.api.post(f"{WHT_URL}{self.w.id}/support/", {"certificate_reference": "X"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.w.refresh_from_db()
        self.assertEqual(self.w.status, "outstanding")


class WhtOnVoidTests(CashBase):
    """Void of an invoice that carried WHT. WP-A posts the refund entries; D supplies the
    split (gross 500, tax 50, cash 450) and the record clean-up."""

    def test_summary_gives_gross_tax_and_cash_to_refund(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "500.00", wht_amount="50.00", wht_rate_percent="10", wht_certificate_reference="CN-T1")
        s = withholding.withholding_summary(inv)
        self.assertEqual((s["gross"], s["wht"], s["cash"]), (D("500"), D("50"), D("450")))

    def test_void_reverses_the_receipt_including_wht_receivable_and_marks_the_record(self):
        inv = self.sale(amount_paid="1000.00", payment_method="bank_transfer", wht_amount="100.00", wht_rate_percent="10", wht_certificate_reference="CN-T1")
        self.assertEqual(self.gl("wht"), D("100"))
        res = self.api.post(f"{URL}{inv.id}/void/", {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.gl("wht"), Z)
        self.assertEqual(SaleWithholding.objects.get(invoice=inv).status, "reversed")
        self.assertEqual(self.api.get(WHT_URL).data["outstanding_count"], 0)
        self.assert_all_balanced()

    def test_delete_marks_the_record_reversed(self):
        inv = self.sale(amount_paid="1000.00", payment_method="bank_transfer", wht_amount="100.00", wht_rate_percent="10", wht_certificate_reference="CN-T1")
        self.assertEqual(self.api.post(f"{URL}{inv.id}/delete_invoice/").status_code, 204)
        self.assertEqual(SaleWithholding.objects.get(invoice=inv).status, "reversed")
        self.assertEqual(self.gl("wht"), Z)

    def test_void_is_refused_once_the_certificate_was_used(self):
        inv = self.sale(amount_paid="1000.00", payment_method="bank_transfer", wht_amount="100.00", wht_rate_percent="10", wht_certificate_reference="CN-T1")
        withholding.mark_supported(SaleWithholding.objects.get(invoice=inv), self.user, "CN-1")
        res = self.api.post(f"{URL}{inv.id}/void/", {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("credit note", res.data["error"])
        inv.refresh_from_db()
        self.assertNotEqual(inv.status, "voided")

    def test_another_invoices_withholding_is_not_touched(self):
        a = self.sale(amount_paid="1000.00", payment_method="bank_transfer", wht_amount="100.00", wht_rate_percent="10", wht_certificate_reference="CN-T1")
        b = self.sale(amount_paid="1000.00", payment_method="bank_transfer", wht_amount="70.00", wht_rate_percent="10", wht_certificate_reference="CN-T1")
        self.api.post(f"{URL}{a.id}/void/", {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        self.assertEqual(SaleWithholding.objects.get(invoice=b).status, "outstanding")
        self.assertEqual(self.gl("wht"), D("70"))


# ─────────────────────────────────────────────────────────────────────────────
class ChequeAccountantExampleTests(CashBase):
    """Ruling section 8: cheques never post to Bank on receipt."""

    def test_cheque_received_dr_undeposited_funds_cr_ar(self):
        inv = self.credit_invoice()
        self.assertEqual(self.pay_with(inv, "2150.00", method="cheque", cheque_number="000123").status_code, 201)
        pay = inv.payments.get()
        self.assertEqual((pay.cheque_status, pay.cheque_number), ("undeposited", "000123"))
        e = self.receipt(pay.id)
        self.assertEqual(self.entry_lines(e), {"undep": (D("2150"), Z), "ar": (Z, D("2150"))})
        self.assertEqual(self.gl("bank"), Z)
        self.assertEqual(self.gl("undep"), D("2150"))

    def test_cheque_taken_at_the_till_also_waits_in_undeposited_funds(self):
        inv = self.sale(amount_paid="2150.00", payment_method="cheque")
        e = self.one_entry("sale", inv.id)
        lines = self.entry_lines(e)
        self.assertEqual(lines["undep"], (D("2150"), Z))
        self.assertNotIn("bank", lines)
        self.assertEqual(inv.payments.get().cheque_status, "undeposited")

    def test_cheque_with_wht_waits_for_the_net_amount(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", method="cheque", wht_rate_percent="10")
        self.assertEqual(self.gl("undep"), D("1950"))
        self.assertEqual(self.gl("wht"), D("200"))

    def test_banked_in_one_batch_matching_the_slip(self):
        a = self.credit_invoice()
        b = self.credit_invoice()
        self.pay_with(a, "2150.00", method="cheque")
        self.pay_with(b, "1000.00", method="cheque")
        ids = [str(a.payments.get().id), str(b.payments.get().id)]
        res = self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": ids, "slip_total": "3150.00", "slip_reference": "SLIP-77"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        # one entry: DR Bank 3,150, CR Undeposited funds 3,150
        e = self.one_entry("bank_deposit", res.data["id"])
        self.assertEqual(self.entry_lines(e), {"bank": (D("3150"), Z), "undep": (Z, D("3150"))})
        self.assertEqual(self.gl("undep"), Z)
        self.assertEqual(self.gl("bank"), D("3150"))
        self.assertEqual({p.cheque_status for p in SalePayment.objects.filter(id__in=ids)}, {"deposited"})
        self.assertEqual(res.data["cheque_count"], 2)

    def test_slip_total_that_does_not_match_is_refused(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", method="cheque")
        res = self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": [str(inv.payments.get().id)], "slip_total": "2000.00"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("slip", res.data["error"])
        self.assertEqual(self.gl("bank"), Z)

    def test_a_cheque_cannot_be_banked_twice(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", method="cheque")
        ids = [str(inv.payments.get().id)]
        self.assertEqual(self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": ids}, format="json").status_code, 201)
        self.assertEqual(self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": ids}, format="json").status_code, 422)
        self.assertEqual(len(self.entries("bank_deposit")), 1)

    def test_only_cheques_can_be_banked(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "100.00", method="bank_transfer")
        res = self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": [str(inv.payments.get().id)]}, format="json")
        self.assertEqual(res.status_code, 422)

    def test_undeposited_list_and_total(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "500.00", method="cheque")
        res = self.api.get(f"{CHQ_URL}undeposited/")
        self.assertEqual([r["amount"] for r in res.data["results"]], ["500.0000"])
        self.assertEqual(res.data["total"], "500.0000")

    def test_bounced_cheque_dr_ar_cr_bank_plus_bank_charge(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", method="cheque")
        pay = inv.payments.get()
        self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": [str(pay.id)]}, format="json")
        res = self.api.post(f"{CHQ_URL}{pay.id}/bounce/", {"reason": "insufficient funds", "bank_charge": "50.00"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        e = self.one_entry("cheque_bounce", pay.id)
        self.assertEqual(self.entry_lines(e), {
            "ar": (D("2150"), Z), "bank": (Z, D("2200")), "bank_charges": (D("50"), Z)})
        self.assertEqual(self.gl("bank"), D("-50"))                    # 2,150 in, 2,150 out, 50 charge
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.amount_paid, inv.amount_due), ("credit", Z, D("2150")))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, D("2150"))
        self.assertEqual(self.gl("ar"), D("2150"))
        pay.refresh_from_db()
        self.assertEqual((pay.cheque_status, pay.bounce_charge), ("bounced", D("50")))
        self.assert_all_balanced()

    def test_bounced_cheque_that_was_never_banked_comes_out_of_undeposited_funds(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", method="cheque")
        pay = inv.payments.get()
        res = self.api.post(f"{CHQ_URL}{pay.id}/bounce/", {"reason": "returned by customer"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        e = self.one_entry("cheque_bounce", pay.id)
        self.assertEqual(self.entry_lines(e), {"ar": (D("2150"), Z), "undep": (Z, D("2150"))})
        self.assertEqual(self.gl("undep"), Z)

    def test_bounce_twice_is_refused(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "100.00", method="cheque")
        pay = inv.payments.get()
        self.assertEqual(self.api.post(f"{CHQ_URL}{pay.id}/bounce/", {}, format="json").status_code, 200)
        self.assertEqual(self.api.post(f"{CHQ_URL}{pay.id}/bounce/", {}, format="json").status_code, 422)
        self.assertEqual(len(self.entries("cheque_bounce")), 1)

    def test_bounced_cheque_with_wht_reverses_the_receivable_too(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", method="cheque", wht_rate_percent="10")
        pay = inv.payments.get()
        self.api.post(f"{CHQ_URL}{pay.id}/bounce/", {}, format="json")
        self.assertEqual(self.gl("wht"), Z)
        self.assertEqual(self.gl("undep"), Z)
        self.assertEqual(self.gl("ar"), D("2150"))
        self.assertEqual(SaleWithholding.objects.get(invoice=inv).status, "reversed")

    def test_staff_cannot_bank_or_bounce_but_can_look(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "100.00", method="cheque")
        pay = inv.payments.get()
        staff = self.staff_client("staff")
        self.assertEqual(staff.get(f"{CHQ_URL}undeposited/").status_code, 200)
        self.assertEqual(staff.post(f"{CHQ_URL}deposit/", {"payment_ids": [str(pay.id)]}, format="json").status_code, 403)
        self.assertEqual(staff.post(f"{CHQ_URL}{pay.id}/bounce/", {}, format="json").status_code, 403)

    def test_other_organisation_cannot_bank_or_bounce_my_cheque(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "100.00", method="cheque")
        pay = inv.payments.get()
        client_b, _ = self.other_org_client()
        self.assertEqual(client_b.get(f"{CHQ_URL}undeposited/").data["results"], [])
        self.assertEqual(client_b.post(f"{CHQ_URL}deposit/", {"payment_ids": [str(pay.id)]}, format="json").status_code, 422)
        self.assertEqual(client_b.post(f"{CHQ_URL}{pay.id}/bounce/", {}, format="json").status_code, 404)
        pay.refresh_from_db()
        self.assertEqual(pay.cheque_status, "undeposited")

    def test_void_before_banking_gives_the_money_back_out_of_undeposited_funds(self):
        inv = self.sale(amount_paid="1000.00", payment_method="cheque")
        res = self.api.post(f"{URL}{inv.id}/void/", {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.gl("undep"), Z)
        self.assertEqual(self.gl("bank"), Z)

    def test_void_after_banking_is_refused_not_misposted(self):
        inv = self.sale(amount_paid="1000.00", payment_method="cheque")
        self.api.post(f"{CHQ_URL}deposit/", {"payment_ids": [str(inv.payments.get().id)]}, format="json")
        res = self.api.post(f"{URL}{inv.id}/void/", {"reason_code": "entered_by_mistake", "reason_note": "Entered by mistake"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertIn("banked", res.data["error"])
        self.assertEqual(self.gl("undep"), Z)
        self.assertEqual(self.gl("bank"), D("1000"))

    def test_mixed_payment_stays_refused(self):
        self.assertEqual(self.post(payment_method="mixed").status_code, 422)
        inv = self.credit_invoice()
        self.assertEqual(self.pay_with(inv, "100", method="mixed").status_code, 400)

    def test_cheque_never_reaches_bank_through_the_credit_customer_path(self):
        from apps.credits.services import CreditService
        inv = self.credit_invoice()
        # a credit customer paying by cheque through the credits screen must not hit Bank either
        before = self.gl("bank")
        self.pay_with(inv, "100.00", method="cheque")
        self.assertEqual(self.gl("bank"), before)


# ─────────────────────────────────────────────────────────────────────────────
class GatewayClearingTests(CashBase):
    def gateway_payment(self, inv, amount, ref="PSK-1", provider="paystack"):
        from apps.sales.services import SaleService
        return SaleService.record_payment_from_gateway(
            invoice=inv, amount=D(str(amount)), reference=ref, channel="card", provider=provider)

    def test_card_receipt_dr_gateway_clearing_cr_ar_not_bank(self):
        inv = self.credit_invoice()
        pay = self.gateway_payment(inv, "2150")
        e = self.receipt(pay.id)
        self.assertEqual(self.entry_lines(e), {"clearing": (D("2150"), Z), "ar": (Z, D("2150"))})
        self.assertEqual(self.gl("bank"), Z)
        self.assertEqual(self.gl("clearing"), D("2150"))
        self.assertTrue(pay.via_gateway)
        self.assertEqual(pay.gateway_provider, "paystack")

    def test_a_transfer_the_merchant_confirms_into_their_own_account_goes_straight_to_bank(self):
        from apps.payments.models import BankTransferClaim
        from apps.payments.services import PaymentService
        inv = self.credit_invoice()
        claim = PaymentService.claim_bank_transfer(inv, amount=D("500"), payer_name="Ada")
        PaymentService.confirm_bank_transfer(claim, self.user)
        pay = inv.payments.get()
        self.assertFalse(pay.via_gateway)
        self.assertEqual(self.entry_lines(self.receipt(pay.id)),
                         {"bank": (D("500"), Z), "ar": (Z, D("500"))})
        self.assertEqual(self.gl("clearing"), Z)

    def test_provider_webhook_settle_lands_in_gateway_clearing(self):
        from types import SimpleNamespace
        from apps.payments.models import PaymentLink
        from apps.payments.services import PaymentService
        inv = self.credit_invoice()
        link = PaymentLink.objects.create(
            organisation=self.org, invoice=inv, provider="paystack", payment_reference="REF-1",
            amount=D("2150"), link_url="https://pay.example/x")
        event = SimpleNamespace(event_id="evt-1", reference="REF-1", status="success", amount=D("2150"),
                                raw={}, succeeded=True, channel="card", provider_reference="PR-1")
        self.assertEqual(PaymentService.settle(self.org, "paystack", event), "settled")
        pay = inv.payments.get()
        self.assertTrue(pay.via_gateway)
        self.assertEqual(self.gl("clearing"), D("2150"))
        self.assertEqual(self.gl("bank"), Z)

    def test_settlement_dr_bank_dr_fees_cr_clearing(self):
        a = self.credit_invoice()
        b = self.credit_invoice()
        pa = self.gateway_payment(a, "2150", ref="PSK-A")
        pb = self.gateway_payment(b, "2150", ref="PSK-B")
        res = self.api.post(GW_URL, {
            "payment_ids": [str(pa.id), str(pb.id)], "net_amount": "4250.00", "reference": "PAYOUT-1",
            "provider": "paystack"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual((res.data["gross_amount"], res.data["fee_amount"], res.data["net_amount"]),
                         ("4300.0000", "50.0000", "4250.0000"))
        e = self.one_entry("gateway_settlement", res.data["id"])
        self.assertEqual(self.entry_lines(e), {
            "bank": (D("4250"), Z), "fees": (D("50"), Z), "clearing": (Z, D("4300"))})
        self.assertEqual(self.gl("clearing"), Z)
        self.assertEqual(self.gl("bank"), D("4250"))
        self.assertEqual(self.gl("fees"), D("50"))
        self.assert_all_balanced()

    def test_a_receipt_settles_once(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        body = {"payment_ids": [str(p.id)], "net_amount": "2100", "reference": "P1"}
        self.assertEqual(self.api.post(GW_URL, body, format="json").status_code, 201)
        body["reference"] = "P2"
        self.assertEqual(self.api.post(GW_URL, body, format="json").status_code, 422)
        self.assertEqual(len(self.entries("gateway_settlement")), 1)

    def test_same_payout_reference_cannot_be_recorded_twice(self):
        a, b = self.credit_invoice(), self.credit_invoice()
        pa, pb = self.gateway_payment(a, "2150", ref="A"), self.gateway_payment(b, "2150", ref="B")
        self.assertEqual(self.api.post(GW_URL, {"payment_ids": [str(pa.id)], "net_amount": "2100", "reference": "DUP", "provider": "paystack"}, format="json").status_code, 201)
        res = self.api.post(GW_URL, {"payment_ids": [str(pb.id)], "net_amount": "2100", "reference": "DUP", "provider": "paystack"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertEqual(len(self.entries("gateway_settlement")), 1)

    def test_bank_amount_above_the_receipts_is_refused(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        res = self.api.post(GW_URL, {"payment_ids": [str(p.id)], "net_amount": "2200"}, format="json")
        self.assertEqual(res.status_code, 422)
        self.assertEqual(self.gl("clearing"), D("2150"))

    def test_stated_fee_that_does_not_add_up_is_refused(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        res = self.api.post(GW_URL, {"payment_ids": [str(p.id)], "net_amount": "2100", "fee_amount": "10"}, format="json")
        self.assertEqual(res.status_code, 422)

    def test_only_gateway_receipts_can_be_settled(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "100", method="bank_transfer")
        res = self.api.post(GW_URL, {"payment_ids": [str(inv.payments.get().id)], "net_amount": "100"}, format="json")
        self.assertEqual(res.status_code, 422)

    def test_unsettled_list(self):
        inv = self.credit_invoice()
        self.gateway_payment(inv, "2150")
        res = self.api.get(f"{GW_URL}unsettled/")
        self.assertEqual(res.data["total"], "2150.0000")
        self.assertEqual(len(res.data["results"]), 1)

    def test_a_person_without_the_sales_tick_cannot_even_look(self):
        inv = self.credit_invoice()
        self.gateway_payment(inv, "2150")
        no_tick = self.staff_client("manager", module_access=None)
        self.assertEqual(no_tick.get(f"{GW_URL}unsettled/").status_code, 403)
        self.assertEqual(no_tick.get(WHT_URL).status_code, 403)
        self.assertEqual(no_tick.get(f"{CHQ_URL}undeposited/").status_code, 403)

    def test_staff_can_look_but_not_settle(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        staff = self.staff_client("staff")
        self.assertEqual(staff.get(f"{GW_URL}unsettled/").status_code, 200)
        self.assertEqual(staff.post(GW_URL, {"payment_ids": [str(p.id)], "net_amount": "2100"}, format="json").status_code, 403)

    def test_other_organisation_cannot_settle_or_see_my_receipts(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        client_b, _ = self.other_org_client()
        self.assertEqual(client_b.get(f"{GW_URL}unsettled/").data["results"], [])
        self.assertEqual(client_b.post(GW_URL, {"payment_ids": [str(p.id)], "net_amount": "2100"}, format="json").status_code, 422)
        self.assertEqual(client_b.get(GW_URL).data["results"], [])
        self.assertEqual(self.gl("clearing"), D("2150"))

    def test_a_settled_card_payment_can_now_be_voided_because_the_refund_flow_follows_the_money(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        self.api.post(GW_URL, {"payment_ids": [str(p.id)], "net_amount": "2100"}, format="json")
        cash_handling.assert_reversal_allowed(inv)          # no longer refused (the refund goes through 2060)

    def test_cash_account_now_follows_the_money(self):
        inv = self.credit_invoice()
        p = self.gateway_payment(inv, "2150")
        self.assertEqual(cash_handling.cash_account_now(p).id, self.acct("clearing").id)
        self.api.post(GW_URL, {"payment_ids": [str(p.id)], "net_amount": "2100"}, format="json")
        p = SalePayment.objects.get(pk=p.pk)
        self.assertEqual(cash_handling.cash_account_now(p).id, self.acct("bank").id)


# ─────────────────────────────────────────────────────────────────────────────
class ControlCheckTests(CashBase):
    def check(self, key):
        from apps.accounting import control_checks
        return {r["key"]: r for r in control_checks.run_checks(self.org)}[key]

    def test_everything_reconciles_after_a_busy_day(self):
        inv = self.credit_invoice()
        self.pay_with(inv, "2150.00", wht_rate_percent="10")
        c = self.credit_invoice()
        self.pay_with(c, "500.00", method="cheque")
        g = self.credit_invoice()
        from apps.sales.services import SaleService
        SaleService.record_payment_from_gateway(g, D("1000"), "R1", channel="card", provider="paystack")
        from apps.accounting import control_checks
        results = control_checks.run_checks(self.org)
        self.assertEqual({r["key"] for r in results},
                         {"accounts_receivable", "accounts_payable", "wht_receivable", "undeposited_funds", "gateway_clearing",
                          "grni", "wht_payable",    # registered by the purchases work
                          "customer_deposits", "refunds_payable"})   # registered by the customer-money work
        for r in results:
            self.assertTrue(r["ok"], r)

    def test_a_stray_posting_to_wht_receivable_is_caught(self):
        AccountingService.post_journal_entry(
            self.org, "stray", date.today(), [(self.acct("wht"), D("300"), Z), (self.acct("bank"), Z, D("300"))],
            self.user, source_type="manual_journal", source_ref="x")
        r = self.check("wht_receivable")
        self.assertFalse(r["ok"])
        self.assertEqual(r["variance"], D("300"))
        self.assertIn("300.00 higher", r["detail"])

    def test_a_stray_posting_to_undeposited_and_gateway_clearing_is_caught(self):
        AccountingService.post_journal_entry(
            self.org, "stray", date.today(), [(self.acct("undep"), D("10"), Z), (self.acct("clearing"), Z, D("10"))],
            self.user, source_type="manual_journal", source_ref="y")
        self.assertFalse(self.check("undeposited_funds")["ok"])
        self.assertFalse(self.check("gateway_clearing")["ok"])

    def test_gl_health_shows_the_checks_and_the_flag(self):
        from apps.accounting.tests import _upgrade_to_business
        _upgrade_to_business(self.org)
        res = self.api.get("/api/v1/accounting/gl-health/")
        self.assertEqual(res.status_code, 200)
        cc = res.data["control_checks"]
        self.assertTrue(cc["all_ok"])
        self.assertEqual(len(cc["checks"]), 9)    # 7 built in + store credit and refunds payable
        AccountingService.post_journal_entry(
            self.org, "stray", date.today(), [(self.acct("wht"), D("5"), Z), (self.acct("bank"), Z, D("5"))],
            self.user, source_type="manual_journal", source_ref="z")
        cc = self.api.get("/api/v1/accounting/gl-health/").data["control_checks"]
        self.assertFalse(cc["all_ok"])
        self.assertEqual(cc["failing"], ["WHT Receivable (tax customers withheld)"])

    def test_daily_run_keeps_one_row_per_check_per_day_and_alerts_once(self):
        from apps.accounting import control_checks
        from apps.accounting.control_check_models import ControlCheckRun
        from apps.notifications.models import Notification
        AccountingService.post_journal_entry(
            self.org, "stray", date.today(), [(self.acct("wht"), D("5"), Z), (self.acct("bank"), Z, D("5"))],
            self.user, source_type="manual_journal", source_ref="z")
        control_checks.run_daily(self.org)
        control_checks.run_daily(self.org)                       # twice the same day: still one row each
        self.assertEqual(ControlCheckRun.objects.filter(organisation=self.org).count(), 9)
        bad = ControlCheckRun.objects.get(organisation=self.org, check_key="wht_receivable")
        self.assertFalse(bad.ok)
        self.assertEqual(bad.variance, D("5"))
        self.assertEqual(Notification.objects.filter(organisation=self.org, title="A ledger check is off").count(), 1)

    def test_daily_run_is_isolated_per_organisation(self):
        from apps.accounting import control_checks
        from apps.accounting.control_check_models import ControlCheckRun
        _c, org_b = self.other_org_client()
        AccountingService.post_journal_entry(
            self.org, "stray", date.today(), [(self.acct("wht"), D("5"), Z), (self.acct("bank"), Z, D("5"))],
            self.user, source_type="manual_journal", source_ref="z")
        control_checks.run_daily(self.org)
        control_checks.run_daily(org_b)
        self.assertTrue(all(r.ok for r in ControlCheckRun.objects.filter(organisation=org_b)))
        self.assertFalse(ControlCheckRun.objects.get(organisation=self.org, check_key="wht_receivable").ok)

    def test_another_work_package_can_add_a_check_and_an_adjustment(self):
        from apps.accounting import control_checks
        control_checks.register_control_check("zz_test", "Test check")(
            lambda org: {"control": D("10"), "subledger": D("4")})
        try:
            self.assertEqual(self.check("zz_test")["variance"], D("6"))
            # the ledger holds 6 the open items do not show (e.g. a refund paid out): open items less (-6)
            control_checks.add_subledger_adjustment("zz_test", lambda org: D("-6"))
            self.assertTrue(self.check("zz_test")["ok"])
        finally:
            control_checks._CHECKS.pop("zz_test", None)
            control_checks._ADJUSTMENTS.pop("zz_test", None)

    def test_a_check_that_raises_is_reported_not_hidden(self):
        from apps.accounting import control_checks

        def boom(org):
            raise RuntimeError("x")
        control_checks.register_control_check("zz_boom", "Boom")(boom)
        try:
            self.assertFalse(self.check("zz_boom")["ok"])
            self.assertTrue(self.check("accounts_receivable")["ok"])
        finally:
            control_checks._CHECKS.pop("zz_boom", None)

    def test_the_celery_task_runs_every_organisation(self):
        from apps.accounting.tasks import run_daily_control_checks
        from apps.accounting.control_check_models import ControlCheckRun
        out = run_daily_control_checks.apply().get()
        self.assertGreaterEqual(out["organisations"], 1)
        self.assertTrue(ControlCheckRun.objects.filter(organisation=self.org).exists())

    def test_the_daily_task_is_on_the_beat_schedule(self):
        from django.conf import settings
        self.assertEqual(settings.CELERY_BEAT_SCHEDULE["run-daily-control-checks"]["task"], "accounting.run_daily_control_checks")
