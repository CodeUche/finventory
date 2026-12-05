from decimal import Decimal

from rest_framework import serializers

from apps.core.validators import validate_file_upload

from .models import Bill, BillFolder, BillItem, BillPayment

# Reasons a person can give when a line's VAT is not claimable (plus the two 'no VAT here' markers).
LINE_REASON_CHOICES = ['', 'private_use', 'entertainment', 'motor_vehicle', 'exempt', 'no_valid_invoice', 'no_vat', 'other']


class BillFolderSerializer(serializers.ModelSerializer):
    children_count = serializers.SerializerMethodField()
    bills_count = serializers.SerializerMethodField()
    ancestors = serializers.SerializerMethodField()

    class Meta:
        model = BillFolder
        fields = ['id', 'name', 'description', 'folder_date', 'parent',
                  'children_count', 'bills_count', 'ancestors', 'created_at']
        read_only_fields = ['id', 'created_at']

    def get_children_count(self, obj):
        annotated = getattr(obj, '_children_count', None)
        if annotated is not None:
            return annotated
        return obj.children.filter(is_deleted=False).count() if hasattr(obj, 'children') else 0

    def get_bills_count(self, obj):
        annotated = getattr(obj, '_bills_count', None)
        if annotated is not None:
            return annotated
        return obj.bills.filter(is_deleted=False).count() if hasattr(obj, 'bills') else 0

    def get_ancestors(self, obj):
        return obj.get_ancestors()


class BillItemSerializer(serializers.ModelSerializer):
    expense_category_name = serializers.CharField(source='expense_category.name', read_only=True)
    expense_category_id = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    account_id = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    product_name = serializers.CharField(source='product.name', read_only=True, default=None)

    class Meta:
        model = BillItem
        fields = ['id', 'description', 'quantity', 'unit_cost', 'line_total',
                  'expense_category', 'expense_category_name', 'expense_category_id',
                  'account', 'account_id', 'product', 'product_name',
                  'capitalise', 'asset_category', 'useful_life_years',
                  'vat_amount', 'vat_claimable', 'vat_reason', 'vat_claimed', 'vat_to_cost',
                  'vat_decision_code', 'vat_decision_text', 'po_item', 'po_quantity', 'grni_cleared']
        read_only_fields = ['id', 'line_total', 'expense_category', 'product', 'vat_claimed', 'vat_to_cost',
                            'vat_decision_code', 'vat_decision_text', 'po_item', 'po_quantity', 'grni_cleared']


class BillPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = BillPayment
        fields = ['id', 'amount', 'payment_date', 'method', 'reference', 'notes', 'recorded_by', 'created_at']
        read_only_fields = ['id', 'recorded_by', 'created_at']


class BillSerializer(serializers.ModelSerializer):
    items = BillItemSerializer(many=True, read_only=True)
    payments = BillPaymentSerializer(many=True, read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    folder_name = serializers.CharField(source='folder.name', read_only=True, allow_null=True)
    source_po_number = serializers.CharField(source='source_purchase_order.po_number', read_only=True, default=None)
    # What the screens need to warn about the supplier on the bill (nothing is looked up outside Audity).
    supplier_vat_registered = serializers.CharField(source='supplier.vat_registered', read_only=True, default='unknown')
    supplier_tax_id = serializers.CharField(source='supplier.tax_id', read_only=True, default='')
    supplier_tin_verified_on = serializers.DateField(source='supplier.tin_verified_on', read_only=True, default=None)
    supplier_tin_format_ok = serializers.SerializerMethodField()
    vat_warnings = serializers.SerializerMethodField()
    vat_claimable_total = serializers.SerializerMethodField()
    vat_added_to_cost_total = serializers.SerializerMethodField()

    def get_supplier_tin_format_ok(self, obj):
        from apps.suppliers.tin import check_tin
        return check_tin(obj.supplier.tax_id)[0] if obj.supplier_id else False

    def _split(self, obj):
        cached = getattr(obj, '_vat_split_cache', None)
        if cached is None:
            from apps.tax import input_vat
            cached = input_vat.booked_split(obj) or input_vat.split_bill(obj.organisation, obj)
            obj._vat_split_cache = cached
        return cached

    def get_vat_claimable_total(self, obj):
        return str(sum((sp.claimable for sp in self._split(obj)), Decimal('0')))

    def get_vat_added_to_cost_total(self, obj):
        return str(sum((sp.to_cost for sp in self._split(obj)), Decimal('0')))

    def get_vat_warnings(self, obj):
        """Plain warnings about this bill's VAT (the supplier shows VAT but cannot be relied on, etc.)."""
        if not obj.tax_amount or obj.tax_amount <= 0:
            return []
        out = []
        sup = obj.supplier
        if sup is not None and sup.vat_registered == 'no':
            out.append("This supplier is marked as not VAT registered but the bill shows VAT. "
                       "That VAT is not valid input VAT, so the whole amount is booked as cost.")
        elif sup is not None and sup.vat_registered == 'unknown':
            if not (sup.tax_id or '').strip() or not (obj.reference or '').strip():
                out.append("We do not know if this supplier is VAT registered, and the bill does not carry "
                           "both the supplier tax ID and the supplier invoice reference. The VAT is booked as cost "
                           "until this is checked.")
            else:
                out.append("This supplier's VAT status is not confirmed. The VAT is counted because the bill shows "
                           "the supplier tax ID and invoice reference. Check the supplier's TIN on the tax authority's website.")
        return out

    class Meta:
        model = Bill
        fields = [
            'id', 'bill_number', 'folder', 'folder_name', 'supplier', 'supplier_name', 'status',
            'issue_date', 'due_date', 'reference', 'source_purchase_order', 'source_po_number',
            'subtotal', 'tax_amount', 'vat_treatment', 'vat_not_claimable_reason',
            'total_amount', 'amount_paid', 'amount_due', 'notes', 'attachment',
            'created_at', 'items', 'payments',
            'vat_split_booked', 'vat_claimable_total', 'vat_added_to_cost_total', 'vat_warnings',
            'supplier_vat_registered', 'supplier_tax_id', 'supplier_tin_verified_on', 'supplier_tin_format_ok',
        ]
        read_only_fields = ['id', 'bill_number', 'source_purchase_order', 'vat_split_booked', 'subtotal', 'total_amount', 'amount_paid', 'amount_due', 'created_at']
        extra_kwargs = {
            'attachment': {'validators': [validate_file_upload], 'required': False},
            'notes': {'max_length': 2000, 'required': False, 'allow_blank': True},
            'reference': {'max_length': 100, 'required': False, 'allow_blank': True},
        }


class BillItemInputSerializer(serializers.Serializer):
    """
    Schema-validated bill line item.

    Replaces the previous DictField(child=any) which accepted arbitrary
    unvalidated keys and values. Each line is now strictly typed with
    explicit bounds on every numeric and text field.
    """

    description = serializers.CharField(max_length=500)
    quantity = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.001"))
    unit_cost = serializers.DecimalField(max_digits=15, decimal_places=4, min_value=Decimal("0.01"))
    # Optional FK references — resolved in the view/service.
    # category_label takes precedence over expense_category_id: the service will
    # get_or_create the ExpenseCategory by name (same pattern as expenses).
    expense_category_id = serializers.UUIDField(required=False, allow_null=True)
    category_label = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=200)
    account_id = serializers.UUIDField(required=False, allow_null=True)
    # Catalogue product. A stock-tracked product's line is booked to Inventory and the
    # quantity is received into stock; leave empty (or use a service) to expense it.
    product_id = serializers.UUIDField(required=False, allow_null=True)
    # Capitalisation: flag a line to be booked as a fixed asset (DR 1500) instead of
    # an expense, and create a FixedAsset register record on approval.
    capitalise = serializers.BooleanField(required=False, default=False)
    asset_category = serializers.CharField(required=False, allow_blank=True, default='', max_length=20)
    useful_life_years = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=100)
    # Input VAT on this line, and whether it can be claimed back. Leave vat_claimable out (or null) to
    # let Audity decide from the supplier's VAT status; false = not claimable (the VAT is added to this
    # line's cost) and needs a reason code.
    vat_amount = serializers.DecimalField(max_digits=15, decimal_places=2, required=False, allow_null=True, min_value=Decimal("0"))
    vat_claimable = serializers.BooleanField(required=False, allow_null=True)
    vat_reason = serializers.ChoiceField(choices=LINE_REASON_CHOICES, required=False, allow_blank=True)
    # Needed only when the typed VAT is above the standard rate on the line (kept in the audit log).
    vat_excess_reason = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def validate(self, attrs):
        if attrs.get('vat_claimable') is False and not attrs.get('vat_reason'):
            raise serializers.ValidationError({'vat_reason': 'Choose why this VAT cannot be claimed back.'})
        return attrs


class CreateBillSerializer(serializers.Serializer):
    # supplier is optional when vendor_name (custom/walk-in) is supplied instead
    supplier = serializers.UUIDField(required=False, allow_null=True)
    vendor_name = serializers.CharField(required=False, allow_blank=True, default='', max_length=255)
    folder = serializers.UUIDField(required=False, allow_null=True)
    issue_date = serializers.DateField()
    due_date = serializers.DateField()
    # max_length prevents oversized free-text fields from being stored
    reference = serializers.CharField(required=False, allow_blank=True, default='', max_length=100)
    tax_amount = serializers.DecimalField(max_digits=15, decimal_places=2, required=False, default=Decimal("0"), min_value=Decimal("0"))
    vat_treatment = serializers.ChoiceField(choices=['standard', 'zero_rated', 'exempt'], required=False)
    vat_not_claimable_reason = serializers.ChoiceField(
        choices=['', 'private_use', 'entertainment', 'motor_vehicle', 'other'], required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True, default='', max_length=2000)
    status = serializers.ChoiceField(
        choices=['draft', 'received', 'approved'],
        required=False,
        default='draft',
    )
    # Use the typed nested serializer — replaces unsafe DictField
    items = BillItemInputSerializer(many=True, min_length=1, max_length=200)

    def validate(self, attrs):
        if not attrs.get('supplier') and not attrs.get('vendor_name', '').strip():
            raise serializers.ValidationError(
                {'supplier': 'Either a supplier or a custom vendor name is required.'}
            )
        return attrs


class RecordBillPaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=15, decimal_places=2, min_value=Decimal("0.01"))
    payment_date = serializers.DateField()
    method = serializers.ChoiceField(choices=['cash', 'bank_transfer', 'cheque', 'pos'], default='cash')
    reference = serializers.CharField(required=False, allow_blank=True, default='', max_length=200)
    notes = serializers.CharField(required=False, allow_blank=True, default='', max_length=1000)
    # Withholding tax: a payment type code from the WHT schedule (GET /tax/wht-schedule/). Leave out for none.
    wht_payment_type = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=30)
