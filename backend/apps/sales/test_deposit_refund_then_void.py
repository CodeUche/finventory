"""QA 0.4.3 regression: a part refund of a deposit, then a void, must leave the books at zero.
Hand figures: invoice 1,075 (1,000 + 75 VAT), customer paid 500 cash in advance, nothing delivered.
  1. Refund 200 of the deposit: cash 500 -> 300, the customer owes 200 on the invoice again.
  2. Void: the customer is owed the 300 still held, NOT 500. Cash ends at 0, receivable at 0, 2060 at 0.
"""
from decimal import Decimal

from apps.sales.test_wpa_refunds import REASON, URL, WpaBase, D


class DepositRefundThenVoid(WpaBase):
    def test_void_after_part_refund_gives_back_only_what_is_still_held(self):
        inv = self.deferred_1075("500.00", "cash")
        res = self.api.post(f"{URL}{inv.id}/refund_deposit/",
                            {"amount": "200.00", "method": "cash", **REASON}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.gl("cash"), D("300"))
        info = self.api.get(f"{URL}{inv.id}/void_preview/").data
        self.assertEqual(info["money_received"], "300.00")          # the dialog says 300 ...
        res = self.void(inv)
        self.assertEqual(res.status_code, 200, res.data)
        # ... so the books must agree: 300 more goes out, nothing else
        self.assertEqual(self.gl("cash"), D("0"), "cash should be back to zero (500 in, 200 + 300 out)")
        self.assertEqual(self.gl("ar"), D("0"), "no receivable may be left on a voided invoice")
        self.assertEqual(self.p2060(), D("0"))
        self.assertEqual(self.gl("deposits"), D("0"))
        self.assert_all_balanced()
