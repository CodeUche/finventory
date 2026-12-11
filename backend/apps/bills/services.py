import logging
from decimal import Decimal
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from apps.expenses.models import ExpenseCategory
from .models import Bill, BillItem, BillPayment

logger = logging.getLogger(__name__)


class BillService:
    @staticmethod
    def _checked_product_id(organisation, product_id):
        """A bill line may only point at a product of the SAME organisation."""
        if not product_id:
            return None
        from apps.inventory.models import Product
        if not Product.objects.filter(id=product_id, organisation=organisation).exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'items': 'One of the products on this bill was not found.'})
        return product_id

    @staticmethod
    def _vat_fields(item):
        """Per-line VAT inputs from a line dict (all optional; see apps/tax/input_vat.py)."""
        from apps.tax.input_vat import q2
        out = {}
        if item.get('vat_amount') is not None:
            out['vat_amount'] = q2(item['vat_amount'])
        if 'vat_claimable' in item:
            out['vat_claimable'] = item['vat_claimable']
        if item.get('vat_reason'):
            out['vat_reason'] = item['vat_reason']
        # A line marked "not claimable" always carries a reason, so the worksheet can show it.
        if out.get('vat_claimable') is False and not out.get('vat_reason'):
            out['vat_reason'] = 'other'
        if out.get('vat_claimable') is not False:
            out['vat_reason'] = out.get('vat_reason', '') if out.get('vat_reason') in ('exempt', 'no_vat') else ''
        return out

    @staticmethod
    def _create_items(bill, items_data, organisation):
        """Create the bill's lines; returns the net subtotal (VAT-exclusive)."""
        subtotal = Decimal('0')
        for item in items_data:
            qty = item['quantity']
            cost = item['unit_cost']
            # line_total can be given exactly (a line cleared from goods received keeps the exact value).
            line = item['line_total'] if item.get('line_total') is not None else qty * cost
            # Resolve category: prefer category_label (get-or-create), fall back to ID
            cat_id = item.get('expense_category_id')
            label = (item.get('category_label') or '').strip()
            if label:
                cat, _ = ExpenseCategory.objects.get_or_create(
                    organisation=organisation, name=label,
                    defaults={'is_income': False},
                )
                cat_id = cat.id
            if item.get('vat_amount') is not None and item.get('vat_typed', True):
                from apps.tax.input_vat import check_typed_vat
                check_typed_vat(organisation, item['vat_amount'], line, item.get('vat_excess_reason', ''),
                                user=getattr(bill, 'created_by', None), where='bill', object_id=bill.id)
            BillItem.objects.create(
                organisation=organisation,
                bill=bill,
                description=item['description'],
                quantity=qty,
                unit_cost=cost,
                line_total=line,
                expense_category_id=cat_id,
                account_id=item.get('account_id'),
                product_id=BillService._checked_product_id(organisation, item.get('product_id')),
                capitalise=item.get('capitalise', False),
                asset_category=item.get('asset_category', '') or '',
                useful_life_years=item.get('useful_life_years'),
                po_item_id=item.get('po_item_id'),
                po_quantity=item.get('po_quantity'),
                grni_cleared=item.get('grni_cleared') or Decimal('0'),
                **BillService._vat_fields(item),
            )
            subtotal += line
        return subtotal

    @staticmethod
    def _line_vat_total(items_data):
        """Sum of the per-line VAT, or None when no line carries its own VAT figure."""
        from apps.tax.input_vat import q2
        vals = [q2(i['vat_amount']) for i in items_data if i.get('vat_amount') is not None]
        total = sum(vals, Decimal('0'))
        return total if total > 0 else None

    @staticmethod
    @transaction.atomic
    def create_bill(validated_data, items_data, organisation, user, strict_gl=False):
        from apps.accounting.services import AccountingService
        issue_date = validated_data.get('issue_date') or timezone.now().date()
        if AccountingService.is_period_locked(organisation, issue_date, user=user):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied(
                AccountingService.closed_year_message(organisation, issue_date)
                or f"The period {issue_date.year}-{issue_date.month:02d} is locked.")

        line_vat = BillService._line_vat_total(items_data)
        if line_vat is not None:
            # Lines carry their own VAT: the bill's VAT is their sum.
            validated_data = {**validated_data, 'tax_amount': line_vat}
        bill = Bill.objects.create(organisation=organisation, created_by=user, **validated_data)
        subtotal = BillService._create_items(bill, items_data, organisation)
        bill.subtotal = subtotal
        bill.total_amount = subtotal + bill.tax_amount
        bill.amount_due = bill.total_amount
        bill.save()

        # Post AP GL entry for bills that arrive as received or approved (not draft)
        if bill.status in (Bill.RECEIVED, Bill.APPROVED):
            from apps.accounting.services import AccountingService, safe_post_gl
            if strict_gl:
                # A bill that clears Goods Received Not Invoiced must reach the ledger or not exist at
                # all: a half-done clearing would leave the received-not-invoiced list wrong.
                AccountingService.post_bill_approved_journal(organisation, bill, user)
                bill.gl_post_status = 'posted'
                bill.save(update_fields=['gl_post_status', 'updated_at'])
            else:
                safe_post_gl(
                    AccountingService.post_bill_approved_journal, organisation, bill, user,
                    model_instance=bill,
                )

        return bill

    @staticmethod
    @transaction.atomic
    def update_bill(bill, validated_data, items_data, organisation):
        """Replace bill header fields and line items atomically."""
        from apps.accounting.services import AccountingService
        issue_date = validated_data.get('issue_date') or bill.issue_date
        # both the date it has and the date it is moving to
        for on in (bill.issue_date, issue_date):
            if AccountingService.is_period_locked(organisation, on):
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied(
                    AccountingService.closed_year_message(organisation, on)
                    or f"The period {on.year}-{on.month:02d} is locked.")

        # Capture old status before applying changes
        old_status = bill.status

        # Update header fields
        for field, value in validated_data.items():
            setattr(bill, field, value)

        # Replace all line items
        bill.items.all().delete()
        subtotal = BillService._create_items(bill, items_data, organisation)
        line_vat = BillService._line_vat_total(items_data)
        if line_vat is not None:
            bill.tax_amount = line_vat
            validated_data = {**validated_data, 'tax_amount': line_vat}
        # The lines were replaced, so the stored VAT decision of the old lines is gone: the worksheet
        # reads the bill live until it is booked again.
        bill.vat_split_booked = False

        bill.subtotal = subtotal
        bill.total_amount = subtotal + (validated_data.get('tax_amount') or bill.tax_amount)
        bill.amount_due = max(Decimal('0'), bill.total_amount - bill.amount_paid)
        bill.save()

        # Post AP GL if bill moves from draft into received/approved for the first time
        if old_status == Bill.DRAFT and bill.status in (Bill.RECEIVED, Bill.APPROVED):
            from apps.accounting.services import AccountingService, safe_post_gl
            safe_post_gl(
                AccountingService.post_bill_approved_journal, organisation, bill, None,
                model_instance=bill,
            )

        return bill

    @staticmethod
    @transaction.atomic
    def record_payment(bill, amount, payment_date, method, reference, notes, user, wht_payment_type=None):
        # Re-read with a row lock so two concurrent payments cannot both pass the
        # balance check, and refuse anything above what is owed — mirrors
        # SaleService.record_payment. Without this a paid bill accepted further
        # payments: amount_paid exceeded the total and the excess was posted to
        # the ledger as cash out against a liability that no longer existed.
        bill = Bill.objects.select_for_update().get(pk=bill.pk)
        if bill.status == Bill.VOIDED:
            raise ValueError("Cannot pay a voided bill")
        if bill.status == Bill.PAID:
            raise ValueError("This bill has already been fully paid.")
        # Approval exists to stop paying for goods that were not ordered or
        # received, or at the wrong price. A draft was never posted to AP at
        # all, so paying it left the supplier with a debit balance and the cost
        # out of profit and loss.
        if bill.status not in (Bill.APPROVED, Bill.PARTIALLY_PAID, Bill.OVERDUE):
            raise ValueError("Approve this bill before paying it.")
        if amount > bill.amount_due:
            raise ValueError(
                f"Payment of {amount} exceeds the outstanding balance of {bill.amount_due}."
            )
        payment = BillPayment.objects.create(
            organisation=bill.organisation,
            bill=bill,
            amount=amount,
            payment_date=payment_date,
            method=method,
            reference=reference,
            notes=notes,
            recorded_by=user,
        )
        bill.amount_paid = (bill.amount_paid or Decimal('0')) + amount
        bill.amount_due = max(Decimal('0'), bill.total_amount - bill.amount_paid)
        if bill.amount_due <= 0:
            bill.status = Bill.PAID
        elif bill.amount_paid > 0:
            bill.status = Bill.PARTIALLY_PAID
        bill.save()

        from apps.accounting.services import AccountingService, safe_post_gl
        if wht_payment_type:
            # We withhold tax from this supplier. The deduction record and the ledger entry
            # (DR Payable, CR Bank net, CR WHT Payable) are made together or not at all: cash
            # and the tax liability must never disagree. The rate comes from the editable schedule
            # and the base EXCLUDES VAT (apps/tax/wht.py).
            from apps.accounting.exceptions import GLAccountNotConfigured
            from apps.tax import wht as wht_service
            wht_service.record_deduction(bill, payment, wht_payment_type, payment_date)
            try:
                AccountingService.post_bill_payment_journal(bill.organisation, bill, payment, user)
            except GLAccountNotConfigured as exc:
                raise ValueError(
                    "Withholding tax cannot be recorded yet: the ledger has no account for %s. "
                    "Set it up in Accounting settings." % exc.role)
        else:
            # Auto-post journal entry (non-blocking)
            safe_post_gl(
                AccountingService.post_bill_payment_journal, bill.organisation, bill, payment, user,
                model_instance=bill,
            )

        return payment

    @staticmethod
    @transaction.atomic
    def approve_bill(bill, approver):
        from apps.core.approvals import check_approval
        check_approval(bill.organisation, bill.created_by, approver, "bill",
                       object_id=bill.id, model_name="Bill")
        bill.status = Bill.APPROVED
        bill.approved_by = approver
        bill.save()

        # A bill raised from a purchase order already reached the ledger when
        # the goods were received (po_receipt) or the PO was converted to a bill
        # (po_convert_to_bill). Posting again on approval, under a different
        # key the duplicate check cannot see, booked the same supplier invoice
        # twice: AP doubled, the cost went to General Expense as well as
        # Inventory, and input VAT was claimed twice. Approval is then a status
        # change only.
        if bill.source_purchase_order_id:
            from apps.accounting.models import JournalEntry
            po_id = str(bill.source_purchase_order_id)
            already_posted = JournalEntry.objects.filter(
                organisation=bill.organisation,
                source_type="po_convert_to_bill",
            ).filter(Q(source_ref=po_id) | Q(source_ref__startswith=f"{po_id}:")).exists()
            if already_posted:
                return bill

        # Auto-post journal entry (non-blocking)
        from apps.accounting.services import AccountingService, safe_post_gl
        safe_post_gl(
            AccountingService.post_bill_approved_journal, bill.organisation, bill, approver,
            model_instance=bill,
        )

        return bill
