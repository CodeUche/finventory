from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from apps.core.mixins import ExportMixin, TenantFilterMixin
from apps.core.permissions import IsStaff, IsManager, plan_requires
from apps.core.permissions import requires_module
# The owner's per-person ticks, enforced server-side (H-2). Mirrors
# useModuleAccess.ts: owners and admins bypass; for everyone else no
# record means no access, and only what was granted is granted.
_ModAccess_bills = requires_module("bills")

from apps.core.throttles import ExemptibleUserRateThrottle, FinancialWriteThrottle

_PlanBills = plan_requires('bills')
from apps.suppliers.models import Supplier
from .models import Bill, BillFolder
from .serializers import BillFolderSerializer, BillSerializer, CreateBillSerializer, RecordBillPaymentSerializer
from .services import BillService


class BillFolderViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    """CRUD for bill folders. GET /bills/folders/, POST, PATCH, DELETE."""
    serializer_class = BillFolderSerializer
    permission_classes = [IsAuthenticated, IsStaff, _PlanBills, _ModAccess_bills]

    def get_queryset(self):
        from django.db.models import Count, IntegerField, OuterRef, Subquery, Value
        from django.db.models.functions import Coalesce
        from .models import Bill

        org = self._get_organisation()
        qs = BillFolder.objects.filter(organisation=org)
        parent = self.request.query_params.get('parent')
        if parent == 'null':
            qs = qs.filter(parent__isnull=True)
        elif parent:
            qs = qs.filter(parent_id=parent)
        # Per-row counts as subqueries — avoids 2 queries per folder (N+1).
        children_sq = (BillFolder.objects.filter(parent=OuterRef('pk'))
                       .values('parent').annotate(c=Count('id')).values('c')[:1])
        bills_sq = (Bill.objects.filter(folder=OuterRef('pk'))
                    .values('folder').annotate(c=Count('id')).values('c')[:1])
        return qs.annotate(
            _children_count=Coalesce(Subquery(children_sq, output_field=IntegerField()), Value(0, output_field=IntegerField())),
            _bills_count=Coalesce(Subquery(bills_sq, output_field=IntegerField()), Value(0, output_field=IntegerField())),
        )

    def perform_create(self, serializer):
        serializer.save(organisation=self._get_organisation())

    @action(detail=True, methods=['get'])
    def contents(self, request, pk=None):
        """GET /bills/folders/{id}/contents/ — folder + children + bills inside."""
        org = self._get_organisation()
        try:
            folder = BillFolder.objects.get(id=pk, organisation=org)
        except BillFolder.DoesNotExist:
            return Response({'error': 'Folder not found'}, status=404)
        children = BillFolder.objects.filter(parent=folder, organisation=org)
        bills = Bill.objects.filter(folder=folder, organisation=org).select_related('supplier').prefetch_related('items', 'payments')
        return Response({
            'folder': BillFolderSerializer(folder).data,
            'children': BillFolderSerializer(children, many=True).data,
            'bills': BillSerializer(bills, many=True).data,
        })


def _copy_vat_fields(item, entry):
    """Carry a line's VAT inputs (amount, claimable?, reason) from the request into the service dict."""
    if item.get('vat_amount') is not None:
        entry['vat_amount'] = item['vat_amount']
    if 'vat_claimable' in item:
        entry['vat_claimable'] = item['vat_claimable']
    if item.get('vat_reason'):
        entry['vat_reason'] = item['vat_reason']
    if item.get('vat_excess_reason'):
        entry['vat_excess_reason'] = item['vat_excess_reason']


def wht_service_tin_ok(supplier):
    from apps.suppliers import tin as tin_helpers
    return tin_helpers.has_valid_tin(supplier)


class BillViewSet(ExportMixin, TenantFilterMixin, viewsets.ModelViewSet):
    idempotent_actions = ("create", "approve", "pay")

    export_filename = 'bills'
    export_fields = [
        ('Bill #', 'bill_number'),
        ('Issue Date', 'issue_date'),
        ('Due Date', 'due_date'),
        ('Supplier', lambda o: o.supplier.name),
        ('Status', 'status'),
        ('Subtotal', 'subtotal'),
        ('Tax', 'tax_amount'),
        ('Total', 'total'),
        ('Amount Due', 'amount_due'),
    ]
    serializer_class = BillSerializer
    permission_classes = [IsAuthenticated, IsStaff, _PlanBills, _ModAccess_bills]
    # Writes: 60/min. Reads: the ordinary per-user hourly allowance — listing
    # both because throttle_classes REPLACES the defaults, so naming only the
    # write throttle left reads charged against the write budget.
    throttle_classes = [FinancialWriteThrottle, ExemptibleUserRateThrottle]

    def get_queryset(self):
        org = self._get_organisation()
        qs = Bill.objects.filter(organisation=org).select_related('supplier', 'source_purchase_order').prefetch_related('items', 'payments')
        status_f = self.request.query_params.get('status')
        if status_f:
            qs = qs.filter(status=status_f)
        date_from = self.request.query_params.get('date_from')
        date_to = self.request.query_params.get('date_to')
        if date_from:
            qs = qs.filter(issue_date__gte=date_from)
        if date_to:
            qs = qs.filter(issue_date__lte=date_to)
        due_date = self.request.query_params.get('due_date')
        if due_date:
            qs = qs.filter(due_date=due_date)
        due_date_from = self.request.query_params.get('due_date_from')
        due_date_to = self.request.query_params.get('due_date_to')
        if due_date_from:
            qs = qs.filter(due_date__gte=due_date_from)
        if due_date_to:
            qs = qs.filter(due_date__lte=due_date_to)
        return qs

    def create(self, request, *args, **kwargs):
        org = self._get_organisation()
        ser = CreateBillSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data

        # Resolve supplier — either by UUID or by auto-creating from vendor_name
        if d.get('supplier'):
            supplier = Supplier.objects.get(id=d['supplier'], organisation=org)
        else:
            vendor_name = d.get('vendor_name', '').strip()
            supplier, _ = Supplier.objects.get_or_create(
                organisation=org,
                name=vendor_name,
                defaults={'code': vendor_name[:50].upper().replace(' ', '-')},
            )

        # Resolve optional folder
        folder = None
        if d.get('folder'):
            try:
                folder = BillFolder.objects.get(id=d['folder'], organisation=org)
            except BillFolder.DoesNotExist:
                pass

        items_data = []
        for item in d['items']:
            # Values are already typed Decimals from BillItemInputSerializer — no casting needed
            entry = {
                'description': item['description'],
                'quantity': item['quantity'],
                'unit_cost': item['unit_cost'],
            }
            # Pass optional FK fields if provided
            if item.get('expense_category_id'):
                entry['expense_category_id'] = item['expense_category_id']
            if item.get('account_id'):
                entry['account_id'] = item['account_id']
            if item.get('product_id'):
                entry['product_id'] = item['product_id']
            # Capitalisation: book this line to Fixed Assets instead of an expense.
            if item.get('capitalise'):
                entry['capitalise'] = True
                entry['asset_category'] = item.get('asset_category', '')
                entry['useful_life_years'] = item.get('useful_life_years')
            _copy_vat_fields(item, entry)
            items_data.append(entry)
        bill_data = {
            'supplier': supplier,
            'folder': folder,
            'issue_date': d['issue_date'],
            'due_date': d['due_date'],
            'reference': d.get('reference', ''),
            'tax_amount': Decimal(str(d.get('tax_amount', '0'))),
            'vat_treatment': d.get('vat_treatment', 'standard'),
            'vat_not_claimable_reason': d.get('vat_not_claimable_reason', ''),
            'notes': d.get('notes', ''),
            'status': d.get('status', 'draft'),
        }
        # A bill entered as approved is approved by whoever entered it, so the Approve button's
        # rule applies: when someone else can approve, they must.
        wants_approval = bill_data['status'] == Bill.APPROVED
        if wants_approval:
            bill_data['status'] = Bill.RECEIVED
        try:
            with transaction.atomic():
                bill = BillService.create_bill(bill_data, items_data, org, request.user)
                if wants_approval:
                    bill = BillService.approve_bill(bill, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.CREATE,
                user=request.user,
                organisation=org,
                model_name='Bill',
                object_id=str(bill.id),
                object_repr=str(bill),
                changes={'total_amount': {'old': None, 'new': str(bill.total_amount)}, 'status': {'old': None, 'new': bill.status}},
                request=request,
            )
        except Exception:
            pass

        return Response(BillSerializer(bill).data, status=status.HTTP_201_CREATED)

    # Statuses that only the dedicated approve / pay / void actions may set,
    # because each carries side effects this endpoint does not perform:
    # amount_paid, the BillPayment records and the GL posting. Writing them
    # directly leaves the bill claiming a settlement that never happened (H-4).
    ACTION_DRIVEN_STATUSES = {
        Bill.APPROVED, Bill.PAID, Bill.PARTIALLY_PAID, Bill.VOIDED,
    }

    def partial_update(self, request, *args, **kwargs):
        """PATCH with only header fields (folder, status, notes, etc.) — no items required."""
        bill = self.get_object()

        new_status = request.data.get('status')
        if new_status and new_status in self.ACTION_DRIVEN_STATUSES:
            return Response(
                {"error": {"message": (
                    "This status is set by recording the actual event. Use the "
                    "Approve, Pay or Void action so the amount paid, the payment "
                    "record and the ledger stay consistent."
                )}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Any other status change skipped what it stands for: draft -> received never booked the
        # bill, and received -> draft made a booked bill editable as if it were not in the books.
        # Back to draft stays possible while nothing has reached the ledger.
        unbooked_back_to_draft = (
            new_status == Bill.DRAFT and bill.status == Bill.RECEIVED
            and not BillService._ledger_entries(bill).exists()
        )
        # Draft -> received books nothing (the entry is posted on approval), so it stays allowed.
        draft_to_received = new_status == Bill.RECEIVED and bill.status == Bill.DRAFT
        if new_status and new_status != bill.status and not (unbooked_back_to_draft or draft_to_received):
            return Response(
                {"error": {"message": (
                    "Change the status from the bill itself: edit it, or use Approve, Pay or Void.")}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed = {'folder', 'status', 'notes', 'reference', 'issue_date', 'due_date', 'tax_amount', 'vat_treatment', 'vat_not_claimable_reason'}
        if bill.status != Bill.DRAFT:
            # Booked already: the VAT, the date and the VAT treatment are in its journal.
            allowed = {'folder', 'status', 'notes', 'reference', 'due_date'}
            money = sorted(set(request.data) & {'issue_date', 'tax_amount', 'vat_treatment', 'vat_not_claimable_reason'})
            if money:
                return Response(
                    {"error": {"message": (
                        f"This bill is already in your books, so {', '.join(money)} can't be changed. "
                        "Void it and record it again with the right figures.")}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        data = {k: v for k, v in request.data.items() if k in allowed}
        if 'vat_treatment' in data and data['vat_treatment'] not in ('standard', 'zero_rated', 'exempt'):
            return Response({'error': 'vat_treatment must be standard, zero_rated or exempt.'}, status=status.HTTP_400_BAD_REQUEST)
        if data.get('vat_not_claimable_reason', '') not in ('', 'private_use', 'entertainment', 'motor_vehicle', 'other'):
            return Response({'error': 'Unknown not-claimable reason.'}, status=status.HTTP_400_BAD_REQUEST)
        org = self._get_organisation()
        if 'folder' in data:
            if data['folder']:
                try:
                    data['folder'] = BillFolder.objects.get(id=data['folder'], organisation=org)
                except BillFolder.DoesNotExist:
                    data['folder'] = None
            else:
                data['folder'] = None
        for field, value in data.items():
            setattr(bill, field, value)
        if 'tax_amount' in data:
            # The total is the lines plus the VAT; changing one without the other broke the bill.
            try:
                bill.tax_amount = Decimal(str(data['tax_amount']))
            except Exception:
                return Response({'error': 'Enter the VAT as a number.'}, status=status.HTTP_400_BAD_REQUEST)
            if bill.tax_amount < 0:
                return Response({'error': 'The VAT cannot be negative.'}, status=status.HTTP_400_BAD_REQUEST)
            bill.total_amount = (bill.subtotal or Decimal('0')) + bill.tax_amount
            bill.amount_due = max(Decimal('0'), bill.total_amount - (bill.amount_paid or Decimal('0')))
        bill.save()
        return Response(BillSerializer(bill).data)

    def destroy(self, request, *args, **kwargs):
        """Only a draft can be deleted: anything else is in the books (or paid), and deleting it
        left its journal and stock behind with no bill. Void it instead."""
        bill = self.get_object()
        if bill.status != Bill.DRAFT or bill.payments.exists():
            return Response(
                {"error": "Only a draft bill can be deleted. Void this bill instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        """PUT / full edit — requires complete CreateBillSerializer payload including items."""
        org = self._get_organisation()
        bill = self.get_object()
        if bill.status not in (Bill.DRAFT, Bill.RECEIVED):
            return Response(
                {'error': 'Only draft or received bills can be edited.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # A bill that clears goods received (Goods Received Not Invoiced) is already in the books against
        # the purchase order lines. Re-keying its lines would break that link, so only the harmless
        # header fields can change; to change amounts, void it and record the supplier's invoice again.
        if bill.items.filter(po_item__isnull=False).exists():
            for f in ('due_date', 'notes'):
                if f in request.data:
                    setattr(bill, f, request.data[f])
            bill.save()
            return Response(BillSerializer(bill).data)
        ser = CreateBillSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data

        if d.get('supplier'):
            supplier = Supplier.objects.get(id=d['supplier'], organisation=org)
        else:
            vendor_name = d.get('vendor_name', '').strip()
            supplier, _ = Supplier.objects.get_or_create(
                organisation=org,
                name=vendor_name,
                defaults={'code': vendor_name[:50].upper().replace(' ', '-')},
            )

        folder = None
        if d.get('folder'):
            try:
                folder = BillFolder.objects.get(id=d['folder'], organisation=org)
            except BillFolder.DoesNotExist:
                pass

        items_data = []
        for item in d['items']:
            entry = {
                'description': item['description'],
                'quantity': item['quantity'],
                'unit_cost': item['unit_cost'],
            }
            if item.get('expense_category_id'):
                entry['expense_category_id'] = item['expense_category_id']
            if item.get('category_label'):
                entry['category_label'] = item['category_label']
            if item.get('account_id'):
                entry['account_id'] = item['account_id']
            if item.get('product_id'):
                entry['product_id'] = item['product_id']
            if item.get('capitalise'):
                entry['capitalise'] = True
                entry['asset_category'] = item.get('asset_category', '')
                entry['useful_life_years'] = item.get('useful_life_years')
            _copy_vat_fields(item, entry)
            items_data.append(entry)

        bill_data = {
            'supplier': supplier,
            'folder': folder,
            'issue_date': d['issue_date'],
            'due_date': d['due_date'],
            'reference': d.get('reference', ''),
            'tax_amount': Decimal(str(d.get('tax_amount', '0'))),
            # An edit that does not mention these keeps what the bill already has.
            'vat_treatment': d.get('vat_treatment', bill.vat_treatment),
            'vat_not_claimable_reason': d.get('vat_not_claimable_reason', bill.vat_not_claimable_reason),
            'notes': d.get('notes', ''),
            # The serializer fills in "draft" when nothing was sent: that is not a request to go back.
            'status': d['status'] if 'status' in request.data else bill.status,
        }
        wants_approval = bill_data['status'] == Bill.APPROVED and bill.status != Bill.APPROVED
        if wants_approval:
            # Approving goes through the same rule as the Approve button (someone else approves
            # when someone else can); the edit itself books the bill first if it was a draft.
            bill_data['status'] = Bill.RECEIVED if bill.status == Bill.DRAFT else bill.status
        try:
            with transaction.atomic():
                bill = BillService.update_bill(bill, bill_data, items_data, org)
                if wants_approval:
                    bill = BillService.approve_bill(bill, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(BillSerializer(bill).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        bill = self.get_object()
        previous_status = bill.status
        try:
            bill = BillService.approve_bill(bill, request.user)
        except ValueError as e:
            # e.g. "You cannot approve a bill you created." — a rule, not a crash.
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.UPDATE,
                user=request.user,
                organisation=self._get_organisation(),
                model_name='Bill',
                object_id=str(bill.id),
                object_repr=str(bill),
                changes={'status': {'old': previous_status, 'new': bill.status}},
                request=request,
            )
        except Exception:
            pass

        return Response(BillSerializer(bill).data)

    @action(detail=True, methods=['post'])
    def pay(self, request, pk=None):
        bill = self.get_object()
        ser = RecordBillPaymentSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        try:
            payment = BillService.record_payment(
                bill, d['amount'], d['payment_date'], d['method'],
                d.get('reference', ''), d.get('notes', ''), request.user,
                wht_payment_type=(d.get('wht_payment_type') or None),
            )
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        # The service updates a row-locked copy, not this instance.
        bill.refresh_from_db()

        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.UPDATE,
                user=request.user,
                organisation=self._get_organisation(),
                model_name='Bill',
                object_id=str(bill.id),
                object_repr=str(bill),
                changes={
                    'amount_paid': {'old': None, 'new': str(bill.amount_paid)},
                    'status': {'old': None, 'new': bill.status},
                    'payment_amount': {'old': None, 'new': str(payment.amount)},
                },
                request=request,
            )
        except Exception:
            pass

        return Response(BillSerializer(bill).data)

    @action(detail=True, methods=['post'], url_path='wht-preview')
    def wht_preview(self, request, pk=None):
        """POST /bills/{id}/wht-preview/ {amount, payment_type, payment_date?}
        What a payment would look like if we withhold tax: the rate (from the schedule), the base (the
        payment WITHOUT VAT), the tax and the cash that leaves the bank. Nothing is saved."""
        from datetime import date as _date
        from apps.tax import wht as wht_service
        bill = self.get_object()
        try:
            amount = Decimal(str(request.data.get('amount')))
            if amount <= 0:
                raise ValueError
        except Exception:
            return Response({'error': 'Enter the amount to pay.'}, status=status.HTTP_400_BAD_REQUEST)
        ptype = (request.data.get('payment_type') or '').strip()
        if not ptype:
            return Response({'error': 'Choose the kind of payment.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            on = _date.fromisoformat(str(request.data.get('payment_date') or timezone.localdate()))
            c = wht_service.preview_for_payment(bill, amount, ptype, on)
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            'payment_type': ptype, 'payment_type_label': c['payment_type_label'],
            'scheduled_rate_percent': str(c['scheduled_rate_percent']), 'rate_percent': str(c['rate_percent']),
            'base_amount': str(c['base_amount']), 'wht_amount': str(c['wht_amount']),
            'gross_paid': str(c['gross_paid']), 'net_paid': str(c['net_paid']),
            'note': c['note'], 'exempt': c['exempt'], 'doubled': c['doubled'], 'due_date': str(c['due_date']),
            'supplier_tin_valid': bool(wht_service_tin_ok(bill.supplier)),
        })

    @action(detail=False, methods=['post'], url_path='vat-preview')
    def vat_preview(self, request):
        """POST /bills/vat-preview/ {supplier, reference?, vat_treatment?, items:[{line_total|quantity+unit_cost,
        vat_amount?, vat_claimable?, vat_reason?}]}
        The default answer to "VAT claimable?" for each line, and the warnings, before the bill is saved."""
        from apps.tax import input_vat
        from apps.core.utils import clean_uuid_param
        org = self._get_organisation()
        supplier = None
        if request.data.get('supplier'):
            supplier = Supplier.objects.filter(
                id=clean_uuid_param(request.data['supplier'], 'supplier'), organisation=org).first()
        registered = bool(org.charges_vat)
        rows, warnings = [], []
        ref = request.data.get('reference') or ''
        items = request.data.get('items') or []
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            return Response({'error': 'Send the lines as a list.'}, status=400)
        for it in items[:200]:
            claimable = it.get('vat_claimable', None)
            d = input_vat.decide(registered, supplier, reference=ref,
                                 bill_treatment=request.data.get('vat_treatment') or 'standard',
                                 line_claimable=claimable if claimable in (True, False) else None,
                                 line_reason=it.get('vat_reason') or '')
            rows.append({'claimable': d.claimable, 'reason_code': d.code, 'reason_text': d.text,
                         'confirmation': d.confirmation, 'added_to_cost': not d.claimable})
        if supplier is not None:
            if supplier.vat_registered == 'no':
                warnings.append("This supplier is marked as not VAT registered. If the bill shows VAT, that VAT is "
                                "not valid input VAT and the whole amount is booked as cost.")
            elif supplier.vat_registered == 'unknown':
                warnings.append("We do not know if this supplier is VAT registered. The VAT counts only if the bill "
                                "carries the supplier tax ID and the supplier invoice reference.")
        if not registered:
            warnings.append("Your business is not marked as registered for VAT, so no input VAT is claimed.")
        return Response({'lines': rows, 'warnings': warnings, 'reasons': input_vat.USER_REASONS})

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        bill = self.get_object()
        previous_status = bill.status
        # Voiding only changed the label: the payable, the input VAT, the stock and any fixed
        # asset the bill booked all stayed in the books while every list left the bill out.
        from apps.accounting.exceptions import PeriodLockedError
        try:
            bill, reversed_on = BillService.void_bill(bill, request.user)
        except (ValueError, PeriodLockedError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if reversed_on:
            message = (f"Bill voided. Its entries were reversed on {reversed_on:%d %b %Y}; "
                       "the month it was first recorded in is left as it was.")
        else:
            message = "Bill voided. It had not reached the ledger, so there was nothing to reverse."

        try:
            from apps.core.models import AuditLog
            AuditLog.log(
                action=AuditLog.UPDATE,
                user=request.user,
                organisation=self._get_organisation(),
                model_name='Bill',
                object_id=str(bill.id),
                object_repr=str(bill),
                changes={'status': {'old': previous_status, 'new': bill.status}},
                request=request,
            )
        except Exception:
            pass

        return Response({**BillSerializer(bill).data, "message": message})
