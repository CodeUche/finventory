"""
The accountant's worked examples, written ONLY against the public API and the ledger
(no WP-D modules imported), so this same file runs against the code before WP-D and shows
the red-first result, then goes green with WP-D.

  ruling section 5: invoice 2,150 (2,000 + 150 VAT), 10% withheld -> tax 200, cash 1,950.
                    DR Bank 1,950, DR WHT Receivable 200, CR AR 2,150.
  ruling section 8: cheque DR Undeposited funds CR AR (not Bank); card DR Gateway clearing CR AR.
"""

from decimal import Decimal

from apps.accounting.models import AccountMapping, JournalLine
from apps.sales.models import SalePayment
from apps.sales.test_new_sale_and_invoice import URL
from apps.sales.test_sales_ledger import LedgerBase

D = Decimal
Z = D("0")


class RedFirstExamples(LedgerBase):
    def lines_for(self, payment):
        out = {}
        for e in __import__("apps.accounting.models", fromlist=["JournalEntry"]).JournalEntry.objects.filter(
            organisation=self.org, source_ref=str(payment.id)
        ):
            for ln in e.lines.select_related("account"):
                d, c = out.get(ln.account.name, (Z, Z))
                out[ln.account.name] = (d + ln.debit, c + ln.credit)
        return out

    def role_name(self, role):
        mapping = AccountMapping.objects.get(organisation=self.org)
        return getattr(mapping, role).name

    def test_wht_2150_ten_percent_is_200_not_215_and_cash_is_1950(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        res = self.api.post(f"{URL}{inv.id}/pay/", {
            "amount": "2150.00", "method": "bank_transfer", "wht_rate_percent": "10"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        pay = SalePayment.objects.get(invoice=inv)
        lines = self.lines_for(pay)
        self.assertEqual(lines[self.role_name("bank_account")], (D("1950"), Z))
        self.assertEqual(lines[self.role_name("wht_receivable_account")], (D("200"), Z))
        self.assertEqual(sum(c for d, c in lines.values()), D("2150"))

    def test_cheque_waits_in_undeposited_funds_not_bank(self):
        inv = self.sale(payment_method="credit", amount_paid="0")
        self.api.post(f"{URL}{inv.id}/pay/", {"amount": "2150.00", "method": "cheque"}, format="json")
        self.assertEqual(self.gl("bank"), Z)

    def test_card_money_waits_in_gateway_clearing_not_bank(self):
        from apps.sales.services import SaleService
        inv = self.sale(payment_method="credit", amount_paid="0")
        SaleService.record_payment_from_gateway(inv, D("2150"), "R1", channel="card", provider="paystack")
        self.assertEqual(self.gl("bank"), Z)
