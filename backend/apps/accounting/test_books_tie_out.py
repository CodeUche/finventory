"""
Books tie-out: one business, one realistic month, checked the way an accountant
checks before signing the statements.

The month (December 2026) is run through the real API and service layer only.
No journal is written by hand: every ledger line comes from the document that
caused it. Opening balances are taken on through the take-on service, the same
path the Opening Balances wizard uses.

The scenario (VAT 7.5%):
  Opening (30 Nov): cash 200,000; bank 1,000,000; customer owes 53,750;
                    supplier is owed 32,250; stock A 100 @ 600, B 50 @ 400;
                    share capital 1,000,000; retained earnings 301,500.
  Sales:   S1 cash sale, A x10 @ 1,000 less 10% (VAT on top) + B x5 @ 1,075 (VAT inside)
           S2 credit sale A x20 @ 1,000, part-paid 10,000 by transfer, then 5 returned
           Q1 quote A x3 + B x2, converted to an invoice (on credit)
           POS A x2 paid 1,150 cash + 1,000 card (split tender)
  Buying:  PO A x50 @ 620 + VAT, received 30 then 20, supplier invoice recorded,
           15,000 paid, 5 returned to the supplier
  Costs:   electricity bill 20,000 + VAT 1,500 (paid); fuel 5,000 cash (Expenses module)
           laptop 600,000 + VAT 45,000 capitalised on a bill (paid), one month's depreciation
  Payroll: one employee, December run approved and paid
  Bank:    December reconciliation of the bank account, one supplier payment unpresented

Then the checks. A check that fails because of an application bug is kept as
xfail with the reason, so it turns green by itself once the bug is fixed
(strict=False on purpose: peer sessions are fixing these areas now).

Run:  pytest apps/accounting/test_books_tie_out.py -v -s
      (-s prints the figures used in the tie-out report)
"""

from datetime import date
from decimal import Decimal

import pytest
from django.db.models import Sum
from django.test import TestCase

from apps.accounting.models import (
    Account, AccountType, BankReconciliation, JournalEntry, JournalLine,
)
from apps.accounting.services import (
    AccountingService, AccountMappingService, ReconciliationMatchingService,
)
from apps.accounting.tests import _auth_client, _make_org, _make_user, _upgrade_to_business

D = Decimal
ZERO = D("0")
MONTH_START = date(2026, 12, 1)
MONTH_END = date(2026, 12, 31)
OPENING_DAY = date(2026, 11, 30)


def _bal(account, date_from=None, date_to=None):
    """Debit-minus-credit movement of one account (posted entries), optional date range."""
    if account is None:
        return ZERO
    q = JournalLine.objects.filter(account=account, journal_entry__status="posted")
    if date_from:
        q = q.filter(journal_entry__entry_date__gte=date_from)
    if date_to:
        q = q.filter(journal_entry__entry_date__lte=date_to)
    agg = q.aggregate(d=Sum("debit"), c=Sum("credit"))
    return (agg["d"] or ZERO) - (agg["c"] or ZERO)


class BooksTieOutDecember2026(TestCase):
    """One test business, one month, every tie-out an accountant checks."""

    # ── scenario ────────────────────────────────────────────────────────────
    @classmethod
    def setUpTestData(cls):
        cls.step_errors = {}
        cls.facts = {}
        cls.user = _make_user("tieout_owner@example.com")
        cls.org = _make_org(cls.user, "Tie Out Trading Ltd")
        _upgrade_to_business(cls.org)
        cls.api = _auth_client(cls.user, cls.org)

        steps = [
            ("master_data", cls._master_data),
            ("opening_balances", cls._opening_balances),
            ("cash_sale_with_discount_incl_and_excl_vat", cls._cash_sale),
            ("credit_sale_part_payment_then_return", cls._credit_sale_payment_return),
            ("quote_converted_to_invoice", cls._quote_to_invoice),
            ("purchase_order_two_receipts_bill_payment_return", cls._purchase_cycle),
            ("expense_with_vat_as_supplier_bill", cls._expense_with_vat),
            ("expense_without_vat_expenses_module", cls._expense_module),
            ("fixed_asset_and_depreciation", cls._fixed_asset),
            ("payroll_run_approved_and_paid", cls._payroll),
            ("pos_split_tender", cls._pos_sale),
            ("bank_reconciliation", cls._bank_reconciliation),
        ]
        for name, fn in steps:
            try:
                fn()
            except Exception as exc:   # keep going: the checks below still say what tied out
                import traceback
                cls.step_errors[name] = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=4)}"

    @classmethod
    def _ok(cls, res, *codes):
        codes = codes or (200, 201)
        assert res.status_code in codes, f"{res.status_code}: {getattr(res, 'data', res)}"
        return res.data

    @classmethod
    def acct(cls, role):
        return AccountMappingService.resolve(cls.org, role)

    @classmethod
    def code(cls, code):
        return Account.objects.filter(organisation=cls.org, code=code).first()

    @classmethod
    def _master_data(cls):
        from apps.customers.models import Customer
        from apps.inventory.models import Product, Warehouse
        from apps.suppliers.models import Supplier
        from apps.tax.models import TaxClass

        cls.wh = Warehouse.objects.create(organisation=cls.org, name="Main", is_default=True)
        cls.vat = TaxClass.objects.create(organisation=cls.org, name="VAT 7.5", rate=D("7.5"))
        cls.prod_a = Product.objects.create(
            organisation=cls.org, sku="A1", name="Widget A (VAT on top)", product_type="physical",
            cost_price=D("600"), selling_price=D("1000"), is_taxable=True, tax_class=cls.vat)
        cls.prod_b = Product.objects.create(
            organisation=cls.org, sku="B1", name="Gadget B (VAT inside)", product_type="physical",
            cost_price=D("400"), selling_price=D("1075"), is_taxable=True, tax_class=cls.vat,
            tax_type="inclusive")
        cls.customer = Customer.objects.create(organisation=cls.org, code="C1", name="Ada Stores")
        cls.supplier = Supplier.objects.create(
            organisation=cls.org, code="S1", name="Diageo Nigeria", tax_id="12345678-0001",
            vat_registered="yes")
        cls.utility = Supplier.objects.create(
            organisation=cls.org, code="S2", name="Ikeja Electric", tax_id="87654321-0001",
            vat_registered="yes")
        cls.laptop_vendor = Supplier.objects.create(
            organisation=cls.org, code="S3", name="Slot Systems", tax_id="11223344-0001",
            vat_registered="yes")

    @classmethod
    def _opening_balances(cls):
        AccountingService.set_opening_balances(cls.org, OPENING_DAY, [
            {"account": cls.acct("cash_account"), "amount": D("200000"), "side": "debit"},
            {"account": cls.acct("bank_account"), "amount": D("1000000"), "side": "debit"},
            {"account": cls.code("3001"), "amount": D("1000000"), "side": "credit"},
            {"account": cls.code("3100"), "amount": D("301500"), "side": "credit"},
        ], created_by=cls.user)
        AccountingService.set_subledger_opening_balances(
            cls.org, OPENING_DAY,
            customers=[{"id": str(cls.customer.id), "amount": "53750", "side": "debit"}],
            suppliers=[{"id": str(cls.supplier.id), "amount": "32250", "side": "credit"}],
            items=[
                {"product_id": str(cls.prod_a.id), "warehouse_id": str(cls.wh.id),
                 "quantity": "100", "unit_cost": "600"},
                {"product_id": str(cls.prod_b.id), "warehouse_id": str(cls.wh.id),
                 "quantity": "50", "unit_cost": "400"},
            ],
            created_by=cls.user,
        )

    @classmethod
    def _sale(cls, **body):
        base = {"customer_id": str(cls.customer.id), "warehouse_id": str(cls.wh.id)}
        base.update(body)
        data = cls._ok(cls.api.post("/api/v1/sales/invoices/", base, format="json"), 201)
        from apps.sales.models import Invoice
        return Invoice.objects.get(id=data["id"])

    @classmethod
    def _cash_sale(cls):
        # A: 10 x 1,000 less 10% = 9,000 net + 675 VAT; B: 5 x 1,075 VAT-inclusive = 5,000 + 375.
        cls.s1 = cls._sale(
            issue_date="2026-12-02", payment_method="cash", amount_paid="15050.00",
            items=[
                {"product_id": str(cls.prod_a.id), "quantity": 10, "unit_price": "1000", "discount_percent": "10"},
                {"product_id": str(cls.prod_b.id), "quantity": 5, "unit_price": "1075"},
            ])
        cls.facts["S1"] = (cls.s1.subtotal, cls.s1.discount_amount, cls.s1.tax_amount, cls.s1.total_amount)

    @classmethod
    def _credit_sale_payment_return(cls):
        cls.s2 = cls._sale(
            issue_date="2026-12-03", payment_method="credit", amount_paid="0",
            items=[{"product_id": str(cls.prod_a.id), "quantity": 20, "unit_price": "1000"}])
        cls._ok(cls.api.post(f"/api/v1/sales/invoices/{cls.s2.id}/pay/",
                             {"amount": "10000", "method": "bank_transfer"}, format="json"), 201)
        item = cls.s2.items.first()
        cls._ok(cls.api.post(f"/api/v1/sales/invoices/{cls.s2.id}/process_return/", {
            "items": [{"sale_item_id": str(item.id), "quantity_returned": "5"}],
            "reason": "other", "notes": "Damaged on delivery", "restocked": True,
            "return_date": "2026-12-06",
        }, format="json"), 201)
        cls.s2.refresh_from_db()
        cls.facts["S2"] = (cls.s2.total_amount, cls.s2.amount_paid, cls.s2.amount_due, cls.s2.status)

    @classmethod
    def _quote_to_invoice(cls):
        q = cls._ok(cls.api.post("/api/v1/quotes/", {
            "customer": str(cls.customer.id), "warehouse": str(cls.wh.id),
            "issue_date": "2026-12-04", "valid_until": "2026-12-31",
            "items": [
                {"product": str(cls.prod_a.id), "quantity": "3", "unit_price": "1000"},
                {"product": str(cls.prod_b.id), "quantity": "2", "unit_price": "1075"},
            ],
        }, format="json"), 201)
        conv = cls._ok(cls.api.post(f"/api/v1/quotes/{q['id']}/convert/"))
        from apps.quotes.models import Quote
        quote = Quote.objects.get(id=q["id"])
        from apps.sales.models import Invoice
        cls.q_inv = Invoice.objects.get(id=conv["invoice_id"])
        cls.facts["Q1"] = (q.get("total_amount"), quote.status,
                           cls.q_inv.total_amount if cls.q_inv else None,
                           cls.q_inv.status if cls.q_inv else None)

    @classmethod
    def _purchase_cycle(cls):
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem
        from apps.purchases.services import (
            PurchaseInvoiceService, PurchaseReturnService, PurchaseService,
        )
        cls.po = PurchaseOrder.objects.create(
            organisation=cls.org, supplier=cls.supplier, warehouse=cls.wh, po_number="PO-TIE-1",
            order_date=date(2026, 12, 1), status="sent", subtotal=D("31000"), tax_amount=D("2325"),
            total_amount=D("33325"), created_by=cls.user)
        cls.po_item = PurchaseOrderItem.objects.create(
            organisation=cls.org, purchase_order=cls.po, product=cls.prod_a, quantity_ordered=D("50"),
            unit_cost=D("620"), tax_rate=D("7.5"), line_total=D("33325"))
        for qty, day in (("30", date(2026, 12, 4)), ("20", date(2026, 12, 8))):
            cls.po.refresh_from_db()
            PurchaseService.receive_purchase_order(
                cls.po, [{"item_id": str(cls.po_item.id), "quantity_received": qty}], cls.user,
                receipt_date=day)
        cls.po.refresh_from_db()
        cls.po_bill = PurchaseInvoiceService.record(
            cls.po, [{"po_item_id": cls.po_item.id, "quantity": D("50")}],
            date(2026, 12, 9), date(2027, 1, 8), "DGO-INV-778", cls.user)
        # A supplier invoice recorded against a PO arrives as "received": it must be
        # approved before it can be paid (a control, not a bug).
        cls._ok(cls.api.post(f"/api/v1/bills/{cls.po_bill.id}/approve/"))
        cls._ok(cls.api.post(f"/api/v1/bills/{cls.po_bill.id}/pay/", {
            "amount": "15000", "payment_date": "2026-12-10", "method": "bank_transfer",
            "reference": "TRF-001"}, format="json"))
        cls.po.refresh_from_db()
        PurchaseReturnService.process_return(
            cls.org, cls.po, [{"product_id": str(cls.prod_a.id), "quantity": "5"}],
            return_date=date(2026, 12, 10), created_by=cls.user)
        cls.po_bill.refresh_from_db()
        cls.facts["PO bill"] = (cls.po_bill.subtotal, cls.po_bill.tax_amount, cls.po_bill.total_amount,
                                cls.po_bill.amount_paid, cls.po_bill.amount_due)

    @classmethod
    def _expense_with_vat(cls):
        # The Expenses module has no VAT field, so a VAT-bearing cost goes through a supplier bill.
        from apps.bills.services import BillService
        cls.power_bill = BillService.create_bill(
            {"supplier": cls.utility, "status": "approved", "issue_date": date(2026, 12, 5),
             "due_date": date(2026, 12, 20), "reference": "IE-DEC-26"},
            [{"description": "Electricity December", "quantity": D("1"), "unit_cost": D("20000"),
              "vat_amount": D("1500"), "category_label": "Utilities"}],
            cls.org, cls.user)
        cls._ok(cls.api.post(f"/api/v1/bills/{cls.power_bill.id}/pay/", {
            "amount": "21500", "payment_date": "2026-12-07", "method": "bank_transfer",
            "reference": "TRF-002"}, format="json"))
        cls.power_bill.refresh_from_db()

    @classmethod
    def _expense_module(cls):
        from apps.expenses.models import Expense
        res = cls.api.post("/api/v1/expenses/", {
            "description": "Generator fuel", "amount": "5000", "expense_date": "2026-12-06",
            "payment_method": "cash", "category_label": "Fuel",
        }, format="json")
        cls._ok(res, 201)
        cls.fuel = Expense.objects.get(id=res.data["id"])

    @classmethod
    def _fixed_asset(cls):
        from apps.bills.services import BillService
        cls.laptop_bill = BillService.create_bill(
            {"supplier": cls.laptop_vendor, "status": "approved", "issue_date": date(2026, 12, 1),
             "due_date": date(2026, 12, 15), "reference": "SLOT-5531"},
            [{"description": "Laptop for accounts", "quantity": D("1"), "unit_cost": D("600000"),
              "vat_amount": D("45000"), "capitalise": True, "asset_category": "computer",
              "useful_life_years": 3}],
            cls.org, cls.user)
        cls._ok(cls.api.post(f"/api/v1/bills/{cls.laptop_bill.id}/pay/", {
            "amount": "645000", "payment_date": "2026-12-02", "method": "bank_transfer",
            "reference": "TRF-003"}, format="json"))
        cls.laptop_bill.refresh_from_db()
        from apps.accounting.models import FixedAsset
        cls.asset = FixedAsset.objects.filter(organisation=cls.org).first()
        assert cls.asset is not None, "capitalised bill line did not register a fixed asset"
        AccountingService.run_depreciation(cls.org, 2026, 12, created_by=cls.user)
        cls.asset.refresh_from_db()
        cls.facts["asset"] = (cls.asset.purchase_cost, getattr(cls.asset, "accumulated_depreciation", None))

    @classmethod
    def _payroll(cls):
        from apps.payroll.models import Employee, PayrollRun
        from apps.payroll.services import PayrollService
        from apps.payroll.models import EmployeeTaxProfile
        emp = Employee.objects.create(
            organisation=cls.org, first_name="Chidi", last_name="Okeke", job_title="Sales Lead",
            department="Sales", hire_date=date(2024, 1, 15), basic_salary=D("400000"),
            housing_allowance=D("100000"), transport_allowance=D("50000"))
        # NHF is opt-in in Audity (EmployeeTaxProfile.nhf_enrolled); enrol so the run carries it.
        EmployeeTaxProfile.objects.create(organisation=cls.org, employee=emp, nhf_enrolled=True)
        cls.payroll_run = PayrollRun.objects.create(
            organisation=cls.org, period_year=2026, period_month=12, processed_by=cls.user)
        PayrollService.run_payroll(cls.payroll_run)
        cls._ok(cls.api.post(f"/api/v1/payroll/runs/{cls.payroll_run.id}/approve/"))
        cls._ok(cls.api.post(f"/api/v1/payroll/runs/{cls.payroll_run.id}/mark_paid/"))
        cls.payroll_run.refresh_from_db()
        r = cls.payroll_run
        cls.facts["payroll"] = dict(
            status=r.status, gross=r.total_gross, net=r.total_net, paye=r.total_paye,
            pension_emp=r.total_pension_employee, pension_empr=r.total_pension_employer,
            nhf=r.total_nhf, nsitf=r.total_nsitf, itf=r.total_itf)

    @classmethod
    def _pos_sale(cls):
        from apps.pos.models import POSOrder
        data = cls._ok(cls.api.post("/api/v1/pos/orders/", {
            "order_type": "takeaway",
            "items": [{"product_id": str(cls.prod_a.id), "quantity": 2, "unit_price": "1000"}],
        }, format="json"), 201)
        cls._ok(cls.api.post(f"/api/v1/pos/orders/{data['id']}/finalize/", {
            "tenders": [{"amount": "1150", "method": "cash"}, {"amount": "1000", "method": "card"}],
        }, format="json"), 201)
        cls.pos_order = POSOrder.objects.get(id=data["id"])
        from apps.sales.models import Invoice
        cls.pos_inv = Invoice.objects.get(id=cls.pos_order.invoice_id)
        cls.facts["POS"] = (cls.pos_inv.subtotal, cls.pos_inv.tax_amount, cls.pos_inv.total_amount,
                            cls.pos_inv.amount_paid, cls.pos_inv.status)

    @classmethod
    def _bank_reconciliation(cls):
        bank = cls.acct("bank_account")
        book = _bal(bank, date_to=MONTH_END)
        # The 15,000 supplier transfer on 10 Dec has not reached the statement yet,
        # so the bank shows 15,000 more than the books.
        cls.recon_statement = book + D("15000")
        data = cls._ok(cls.api.post("/api/v1/accounting/reconciliations/", {
            "account": str(bank.id), "period_start": str(MONTH_START), "period_end": str(MONTH_END),
            "statement_closing_balance": str(cls.recon_statement),
        }, format="json"), 201)
        cls.recon = BankReconciliation.objects.get(id=data["id"])
        cls._ok(cls.api.post(f"/api/v1/accounting/reconciliations/{cls.recon.id}/populate_from_ledger/"))
        lines = list(cls.recon.lines.all())
        clear = [str(l.id) for l in lines if l.amount != D("-15000")]
        cls._ok(cls.api.post(f"/api/v1/accounting/reconciliations/{cls.recon.id}/bulk_set_cleared/",
                             {"line_ids": clear, "is_cleared": True}, format="json"))
        cls.recon.refresh_from_db()

    # ── helpers for the checks ──────────────────────────────────────────────
    def tb_totals(self):
        dr = cr = ZERO
        for row in AccountingService.trial_balance(self.org):
            debit_normal = row["type"] in (AccountType.ASSET, AccountType.EXPENSE, AccountType.COST_OF_GOODS)
            bal = row["balance"]
            if (debit_normal and bal >= 0) or (not debit_normal and bal < 0):
                dr += abs(bal)
            else:
                cr += abs(bal)
        return dr, cr

    # ── 0. the month actually ran ───────────────────────────────────────────
    def test_00_every_step_ran_through_the_service_layer(self):
        self.assertEqual(self.step_errors, {}, "\n\n".join(f"[{k}] {v}" for k, v in self.step_errors.items()))

    def test_01_print_figures_for_the_report(self):
        bs = AccountingService.balance_sheet(self.org)
        dr, cr = self.tb_totals()
        print("\n==== BOOKS TIE-OUT FIGURES ====")
        for k, v in self.facts.items():
            print(f"{k}: {v}")
        print(f"TB debits {dr} credits {cr}")
        print(f"BS assets {bs['total_assets']} liabilities {bs['total_liabilities']} equity {bs['total_equity']} "
              f"CYE {bs['current_year_earnings']} balanced {bs['balanced']} diff {bs['unreconciled_amount']}")
        for row in sorted(AccountingService.trial_balance(self.org), key=lambda r: r["code"]):
            print(f"  {row['code']:>6} {row['name'][:38]:<38} {row['type']:<10} {row['balance']:>14}")
        for e in JournalEntry.objects.filter(organisation=self.org).order_by("entry_date", "created_at"):
            ls = list(e.lines.all())
            print(f"  JE {e.entry_date} {e.source_type:<22} {str(e.source_ref)[:20]:<20} "
                  f"Dr {sum(l.debit for l in ls):>12} Cr {sum(l.credit for l in ls):>12} {e.status}")

    # ── 1. double entry ─────────────────────────────────────────────────────
    def test_10_every_journal_balances(self):
        bad = []
        for e in JournalEntry.objects.filter(organisation=self.org):
            d = sum((l.debit for l in e.lines.all()), ZERO)
            c = sum((l.credit for l in e.lines.all()), ZERO)
            if d != c or d == 0:
                bad.append((e.source_type, e.source_ref, d, c))
        self.assertEqual(bad, [])

    def test_11_trial_balance_debits_equal_credits(self):
        dr, cr = self.tb_totals()
        self.assertEqual(dr, cr)
        self.assertGreater(dr, ZERO)

    def test_12_take_on_suspense_is_zero(self):
        self.assertEqual(_bal(self.code("3900")), ZERO)

    def test_13_every_document_has_exactly_one_live_journal(self):
        """Each sale, bill, payment, receipt and return has one journal of its own, not
        none and not two. Reversal pairs (an entry and its reversal) count as zero."""
        reversed_ids = set(JournalEntry.objects.filter(
            organisation=self.org, source_type="reversal").values_list("source_ref", flat=True))
        live = [e for e in JournalEntry.objects.filter(organisation=self.org).exclude(source_type="reversal")
                if str(e.id) not in reversed_ids]

        def count(types, ref):
            return sum(1 for e in live if e.source_type in types and str(e.source_ref).split(":")[0] == str(ref))

        problems = []
        for inv in (self.s1, self.s2, self.q_inv, self.pos_inv):
            n = count({"sale"}, inv.id)
            if n != 1:
                problems.append(f"invoice {inv.invoice_number}: {n} sale journals")
        for bill in (self.power_bill, self.laptop_bill):
            n = count({"bill", "bill_approved"}, bill.id)
            if n != 1:
                problems.append(f"bill {bill.bill_number}: {n} bill journals")
        from apps.bills.models import BillPayment
        for p in BillPayment.objects.filter(organisation=self.org):
            n = count({"bill_payment"}, p.id)
            if n != 1:
                problems.append(f"bill payment {p.amount}: {n} journals")
        from apps.sales.models import SalePayment, SaleReturn
        for p in SalePayment.objects.filter(organisation=self.org, in_sale_journal=False).exclude(
                invoice=self.pos_inv):
            n = sum(1 for e in live if str(e.source_ref).split(":")[0] == str(p.id))
            if n != 1:
                problems.append(f"sale payment {p.amount} {p.method}: {n} journals")
        # POS: one receipt journal for the order, carrying both tenders.
        if count({"pos_receipt"}, self.pos_order.id) != 1:
            problems.append(f"POS order: {count({'pos_receipt'}, self.pos_order.id)} receipt journals")
        for r in SaleReturn.objects.filter(organisation=self.org):
            n = sum(1 for e in live if str(e.source_ref).split(":")[0] == str(r.id))
            if n != 1:
                problems.append(f"sale return {r.id}: {n} journals")
        receipts = [e for e in live if e.source_type == "po_receipt"]
        if len(receipts) != 2:
            problems.append(f"PO receipts: {len(receipts)} journals for 2 deliveries")
        if self.payroll_run is not None:
            if count({"payroll"}, self.payroll_run.id) != 1:
                problems.append(f"payroll run: {count({'payroll'}, self.payroll_run.id)} accrual journals")
        if count({"expense"}, self.fuel.id) != 1:
            problems.append(f"expense: {count({'expense'}, self.fuel.id)} journals")
        self.assertEqual(problems, [])

    # ── 2. statements ───────────────────────────────────────────────────────
    def test_20_balance_sheet_balances(self):
        bs = AccountingService.balance_sheet(self.org)
        self.assertTrue(bs["balanced"], bs["unreconciled_amount"])
        self.assertEqual(bs["total_assets"], bs["total_liabilities"] + bs["total_equity"])

    def test_21_pnl_profit_equals_change_in_retained_earnings(self):
        from apps.reports.services import ReportService
        pnl = ReportService.profit_and_loss(self.org, MONTH_START, MONTH_END)
        bs = AccountingService.balance_sheet(self.org)
        opening_re = D("301500")
        closing_re = _bal(self.code("3100")) * -1 + bs["current_year_earnings"]
        self.assertEqual(pnl["ledger_reconciliation"]["difference"], ZERO)
        self.assertEqual(pnl["net_profit"], closing_re - opening_re)

    def test_22_pnl_shows_vat_exclusive_revenue_net_of_returns_and_discount(self):
        """Worked example. Revenue (net of VAT):
            S1  9,000 (A after 10% off) + 5,000 (B, VAT taken out of 5,375) = 14,000
            S2  20,000 less return 5,000                                     = 15,000
            Q1  3,000 + 2,000 (2 x 1,075 / 1.075)                            =  5,000
            POS 2,000                                                        =  2,000
                                                                     total   36,000"""
        from apps.reports.services import ReportService
        pnl = ReportService.profit_and_loss(self.org, MONTH_START, MONTH_END)
        self.assertEqual(pnl["revenue"]["gross_sales"], D("36000"))
        rev = -_bal(self.acct("revenue_account"), MONTH_START, MONTH_END)
        self.assertEqual(rev, D("36000"))

    # ── 3. subledgers vs control accounts ───────────────────────────────────
    def test_30_receivables_ledger_equals_customer_balances(self):
        """Accounts Receivable = what the customer record says is owed.
        53,750 opening + S2 (21,500 - 10,000 paid - 5,375 returned = 6,125) + Q1 (5,375) = 65,250"""
        self.customer.refresh_from_db()
        ar = _bal(self.acct("accounts_receivable"))
        self.assertEqual(ar, D("65250"), "AR vs worked example")
        self.assertEqual(ar, self.customer.outstanding_balance, "AR vs customer balance")

    def test_30b_receivables_open_invoices_equal_control_account(self):
        """Open invoices (what AR aging lists) + the opening balance = Accounts Receivable."""
        from apps.sales.models import Invoice
        open_invoices = Invoice.objects.filter(organisation=self.org).exclude(
            status__in=("voided", "draft", "proforma")).aggregate(t=Sum("amount_due"))["t"] or ZERO
        self.s2.refresh_from_db()
        self.assertEqual(self.s2.amount_due, D("6125"), "S2 amount due after payment and return")
        self.assertEqual(_bal(self.acct("accounts_receivable")), open_invoices + D("53750"))

    def test_31_payables_ledger_equals_worked_example(self):
        """Opening 32,250 + PO bill after payment and return. The PO bill is 31,000 + 2,325 = 33,325,
        15,000 paid, 5 x 620 = 3,100 + 232.50 VAT returned: 14,992.50 owed. Total 47,242.50.
        The electricity and laptop bills are paid in full."""
        self.assertEqual(-_bal(self.acct("accounts_payable")), D("47242.50"))

    @pytest.mark.xfail(strict=False, reason=(
        "BUG: a purchase return after the supplier invoice is booked credits AP in the ledger "
        "(DR AP 3,332.50) but never lowers the bill's amount_due (still 18,325, should be 14,992.50). "
        "AP aging and the Pay button overstate what is owed by the return, and the bill can be "
        "overpaid. PurchaseReturnService.process_return, apps/purchases/services.py:562-705."))
    def test_31a_payables_open_bills_equal_control_account(self):
        from apps.bills.models import Bill
        open_bills = Bill.objects.filter(organisation=self.org).exclude(
            status__in=("draft", "voided")).aggregate(t=Sum("amount_due"))["t"] or ZERO
        self.po_bill.refresh_from_db()
        self.assertEqual(self.po_bill.amount_due, D("14992.50"), "PO bill amount due after return")
        self.assertEqual(-_bal(self.acct("accounts_payable")), open_bills + D("32250"))

    @pytest.mark.xfail(strict=False, reason=(
        "BUG: the app's own AP check (GL Health and the 0.4.3 control check) compares AP with "
        "SUM(Bill.amount_due) only, so a supplier opening balance (Supplier.opening_balance, taken on "
        "through the wizard) shows as a false variance, and draft or voided bills would count as owed. "
        "accounting/services.py:3177 and accounting/control_checks.py:182. Blocks the period-close checklist."))
    def test_31b_app_payables_check_agrees(self):
        recon = {s["name"]: s for s in AccountingService.gl_health_reconciliations(self.org)["subledgers"]}
        self.assertTrue(recon["Accounts Payable"]["reconciled"], recon["Accounts Payable"])

    INVENTORY_BUG = (
        "BUG: a purchase return credits Inventory in the ledger at the billed price (5 x 620 = 3,100) "
        "but the stock movement is valued at average cost (5 x 608.1967 = 3,040.98), so stock "
        "valuation runs 59.02 above the Inventory account. purchases/services.py:636-640 passes "
        "unit_cost=620, inventory/services.py:82 and :145 ignore it for outbound movements and "
        "use average cost; the ledger credit is the billed value (purchases/services.py:627, 691).")

    @pytest.mark.xfail(strict=False, reason=INVENTORY_BUG)
    def test_32_inventory_subledger_equals_inventory_account(self):
        """Stock on hand x average cost = Inventory account, to the kobo."""
        from apps.inventory.models import StockItem
        value = sum((si.quantity_on_hand * si.average_cost
                     for si in StockItem.objects.filter(organisation=self.org)), ZERO)
        inv = _bal(self.acct("inventory_account"))
        self.assertEqual(inv.quantize(D("0.01")), value.quantize(D("0.01")))

    @pytest.mark.xfail(strict=False, reason=INVENTORY_BUG)
    def test_32b_app_inventory_check_agrees(self):
        recon = {s["name"]: s for s in AccountingService.gl_health_reconciliations(self.org)["subledgers"]}
        self.assertTrue(recon["Inventory"]["reconciled"], recon["Inventory"])

    def test_33_stock_quantities(self):
        """A: 100 + 50 bought - 5 returned to supplier - 10 - 20 + 5 - 3 - 2 sold/returned = 115.
        B: 50 - 5 - 2 = 43."""
        from apps.inventory.models import StockItem
        qty = {si.product_id: si.quantity_on_hand for si in StockItem.objects.filter(organisation=self.org)}
        self.assertEqual(qty.get(self.prod_a.id), D("115"))
        self.assertEqual(qty.get(self.prod_b.id), D("43"))

    def test_34_payroll_liabilities_tie_to_the_run(self):
        run = self.payroll_run
        liab = {a.name.lower(): -_bal(a) for a in Account.objects.filter(
            organisation=self.org, account_type=AccountType.LIABILITY)}
        paye = sum((v for k, v in liab.items() if "paye" in k), ZERO)
        pension = sum((v for k, v in liab.items() if "pension" in k), ZERO)
        nhf = sum((v for k, v in liab.items() if "nhf" in k), ZERO)
        net_pay = -_bal(AccountingService.net_salaries_payable_account(self.org))
        self.assertEqual(run.status, "paid")
        self.assertEqual(paye, run.total_paye)
        self.assertEqual(pension, run.total_pension_employee + run.total_pension_employer)
        self.assertEqual(nhf, run.total_nhf)
        self.assertEqual(net_pay, ZERO, "net salaries still payable after the run was paid")
        self.assertGreater(run.total_paye, ZERO)
        self.assertGreater(run.total_nhf, ZERO)

    # ── 4. VAT ──────────────────────────────────────────────────────────────
    def test_40_vat_return_output_equals_output_vat_account(self):
        """Output VAT: S1 675 + 375; S2 1,500 - 375 returned; Q1 225 + 150; POS 150 = 2,700."""
        from apps.tax.vat import compute_vat
        v = compute_vat(self.org, MONTH_START, MONTH_END)
        gl_out = -_bal(self.acct("vat_output_account"), MONTH_START, MONTH_END)
        self.assertEqual(v["output_vat"], gl_out)
        self.assertEqual(gl_out, D("2700"))
        self.assertEqual(v["reconciliation"]["output_difference"], ZERO)

    def test_41_vat_return_input_equals_input_vat_account(self):
        """Input VAT: PO bill 2,325 - 232.50 returned; electricity 1,500; laptop 45,000 = 48,592.50."""
        from apps.tax.vat import compute_vat
        v = compute_vat(self.org, MONTH_START, MONTH_END)
        gl_in = _bal(self.acct("vat_input_account"), MONTH_START, MONTH_END)
        self.assertEqual(gl_in, D("48592.50"))
        self.assertEqual(v["input_vat_recoverable"], gl_in)
        self.assertEqual(v["reconciliation"]["input_difference"], ZERO)

    # ── 5. cash ─────────────────────────────────────────────────────────────
    def test_50_pos_split_tender_lands_in_cash_and_bank(self):
        pos_lines = JournalLine.objects.filter(
            journal_entry__organisation=self.org,
            journal_entry__source_ref__startswith=str(self.pos_order.id))
        cash_in = sum((l.debit - l.credit for l in pos_lines if l.account_id == self.acct("cash_account").id), ZERO)
        bank_in = sum((l.debit - l.credit for l in pos_lines if l.account_id == self.acct("bank_account").id), ZERO)
        sale_lines = JournalLine.objects.filter(journal_entry__organisation=self.org,
                                                journal_entry__source_ref=str(self.pos_inv.id))
        cash_in += sum((l.debit - l.credit for l in sale_lines if l.account_id == self.acct("cash_account").id), ZERO)
        bank_in += sum((l.debit - l.credit for l in sale_lines if l.account_id == self.acct("bank_account").id), ZERO)
        self.assertEqual((cash_in, bank_in), (D("1150"), D("1000")))

    @pytest.mark.xfail(strict=False, reason=(
        "BUG: the Cash Flow report (reports/services.py:870-905) is not read from the ledger. It counts "
        "sale payments (by received_at) in and logged expenses out, and leaves out supplier bill "
        "payments, payroll, the fixed asset purchase, POS card money already counted, refunds and "
        "transfers. It does not reconcile to the movement on Cash and Bank."))
    def test_51_cash_flow_statement_ties_to_change_in_cash(self):
        from apps.reports.services import ReportService
        cf = ReportService.cash_flow(self.org, MONTH_START, MONTH_END)
        change = (_bal(self.acct("cash_account"), MONTH_START, MONTH_END)
                  + _bal(self.acct("bank_account"), MONTH_START, MONTH_END))
        self.assertEqual(cf["net_cash_flow"], change)

    def test_52_bank_reconciliation_has_no_unexplained_difference(self):
        recon = self.recon
        book = ReconciliationMatchingService.compute_book_balance(recon)
        uncleared = sum((l.amount for l in recon.lines.filter(is_cleared=False)), ZERO)
        self.assertEqual(uncleared, D("-15000"))
        # statement = book - uncleared items (an unpresented payment is negative on the book side)
        self.assertEqual(recon.statement_closing_balance, book - uncleared)

    def test_53_bank_reconciliation_cannot_be_signed_off_with_a_difference(self):
        """A reconciliation whose statement balance does not agree must not be marked reconciled."""
        bank = self.acct("bank_account")
        res = self.api.post("/api/v1/accounting/reconciliations/", {
            "account": str(bank.id), "period_start": "2026-11-01", "period_end": "2026-11-30",
            "statement_closing_balance": "999.00",
        }, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        res = self.api.post(f"/api/v1/accounting/reconciliations/{res.data['id']}/mark_reconciled/")
        self.assertEqual(res.status_code, 400, "signed off with a 1.2m difference")
