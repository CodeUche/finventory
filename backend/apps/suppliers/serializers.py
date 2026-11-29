import uuid

from rest_framework import serializers

from apps.core.validators import validate_same_org_account

from .models import Supplier
from . import tin as tin_helpers


class SupplierSerializer(serializers.ModelSerializer):
    code = serializers.CharField(max_length=50, required=False, default="")
    payable_account_code = serializers.CharField(
        source="payable_account.code", read_only=True, default=None
    )
    payable_account_name = serializers.CharField(
        source="payable_account.name", read_only=True, default=None
    )

    # The TIN format check and where to go for the manual NRS check. Read-only
    # helpers for the supplier and bill screens; nothing here calls an outside service.
    tin_format_ok = serializers.SerializerMethodField()
    tin_message = serializers.SerializerMethodField()
    tin_check_url = serializers.SerializerMethodField()
    tin_check_prompt = serializers.SerializerMethodField()
    tin_verified_by_name = serializers.SerializerMethodField()

    def get_tin_format_ok(self, obj):
        return tin_helpers.check_tin(obj.tax_id)[0]

    def get_tin_message(self, obj):
        return tin_helpers.check_tin(obj.tax_id)[1]

    def get_tin_check_url(self, obj):
        return tin_helpers.check_url()

    def get_tin_check_prompt(self, obj):
        return tin_helpers.CHECK_PROMPT

    def get_tin_verified_by_name(self, obj):
        u = obj.tin_verified_by
        return (u.get_full_name() or u.email) if u else None

    def validate_tax_id(self, value):
        value = (value or "").strip()
        if value:
            ok, msg = tin_helpers.check_tin(value)
            if not ok:
                raise serializers.ValidationError(msg)
        return value

    def validate(self, attrs):
        # Without a "TIN verified" date there is nothing to keep: a changed TIN
        # clears an old verification (it was for the old number).
        inst = self.instance
        if inst is not None and "tax_id" in attrs and attrs["tax_id"] != inst.tax_id                 and "tin_verified_on" not in attrs:
            attrs["tin_verified_on"] = None
            attrs["tin_verified_by"] = None
        if attrs.get("tin_verified_on") and not (attrs.get("tax_id", getattr(inst, "tax_id", "")) or "").strip():
            raise serializers.ValidationError({"tin_verified_on": "Enter the TIN before saying it was verified."})
        return attrs

    def update(self, instance, validated_data):
        if validated_data.get("tin_verified_on"):
            req = self.context.get("request")
            validated_data["tin_verified_by"] = getattr(req, "user", None)
        return super().update(instance, validated_data)

    class Meta:
        model = Supplier
        fields = [
            "id", "code", "name", "contact_person", "email", "phone",
            "address", "tax_id", "vat_registered", "vat_status_reason",
            "tin_verified_on", "tin_verified_by_name", "payee_type", "wht_payment_type",
            "tin_format_ok", "tin_message", "tin_check_url", "tin_check_prompt",
            "payment_terms_days", "notes",
            "opening_balance", "opening_balance_date",
            "payable_account", "payable_account_code", "payable_account_name",
            "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "opening_balance", "opening_balance_date", "created_at", "updated_at"]

    def validate_payable_account(self, value):
        return validate_same_org_account(value, self.context.get("request"))

    def create(self, validated_data):
        if validated_data.get("tin_verified_on"):
            req = self.context.get("request")
            validated_data["tin_verified_by"] = getattr(req, "user", None)
        if not validated_data.get("code"):
            name = validated_data.get("name", "")
            prefix = (name[:3].upper().replace(" ", "") or "SUP").ljust(3, "X")[:3]
            suffix = uuid.uuid4().hex[:6].upper()
            validated_data["code"] = f"{prefix}-{suffix}"
        return super().create(validated_data)
