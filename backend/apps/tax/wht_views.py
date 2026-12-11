"""
Withholding tax on PURCHASES: rate schedule, settings, deductions and remittances (WP-B, 0.4.3).

    GET/POST/PATCH/DELETE /tax/wht-schedule/        the editable rate schedule (effective-dated rows)
    GET /tax/wht-schedule/payment-types/            the codes + labels to pick from on a payment
    GET/PATCH /tax/wht-settings/                    small-supplier threshold, no-TIN multiplier, remit day
    GET /tax/wht-deductions/                        tax withheld from supplier payments (+ ?status=)
    GET /tax/wht-deductions/summary/                what is still to pay over, and what is overdue
    POST /tax/wht-deductions/remit/                 pay over: DR WHT Payable, CR Bank, with a remittance record
    POST /tax/wht-deductions/{id}/certificate/      record that the credit note was given to the supplier
    GET /tax/wht-remittances/                       the remittance records

Every endpoint is scoped to the requesting organisation and gated like the rest of the tax module
(accountant role + the 'tax' module tick). Rate and settings changes are written to the audit trail
with the old and new values.
"""
from datetime import date as _date
from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.mixins import TenantFilterMixin
from apps.core.permissions import IsAccountant, requires_module

from . import wht as wht_service
from .models import WHTDeduction, WHTRemittance, WHTScheduleRate, WHTSettings

_ModAccess_tax = requires_module("tax")
_PERMS = [IsAuthenticated, IsAccountant, _ModAccess_tax]


def _audit(request, org, model_name, obj, action_name, changes):
    try:
        from apps.core.models import AuditLog
        AuditLog.log(action=getattr(AuditLog, action_name), user=request.user, organisation=org,
                     model_name=model_name, object_id=str(obj.id), object_repr=str(obj), changes=changes,
                     request=request)
    except Exception:
        pass


class WHTScheduleRateSerializer(serializers.ModelSerializer):
    class Meta:
        model = WHTScheduleRate
        fields = ["id", "payment_type", "label", "company_rate", "individual_rate", "effective_from",
                  "is_active", "notes"]
        read_only_fields = ["id"]

    def _check_rate(self, v):
        if v < 0 or v > 100:
            raise serializers.ValidationError("A rate is between 0 and 100.")
        return v

    def validate_company_rate(self, v):
        return self._check_rate(v)

    def validate_individual_rate(self, v):
        return self._check_rate(v)

    def validate_payment_type(self, v):
        v = (v or "").strip().lower().replace(" ", "_")
        if not v:
            raise serializers.ValidationError("Enter a code for this kind of payment.")
        return v


class WHTScheduleViewSet(TenantFilterMixin, viewsets.ModelViewSet):
    serializer_class = WHTScheduleRateSerializer
    permission_classes = _PERMS
    queryset = WHTScheduleRate.objects.all()

    def get_queryset(self):
        org = self._get_organisation()
        wht_service.seed_default_schedule(org)      # first look: the starting schedule appears
        return WHTScheduleRate.objects.filter(organisation=org)

    def list(self, request, *args, **kwargs):
        resp = super().list(request, *args, **kwargs)
        data = resp.data
        resp.data = {"results": data["results"] if isinstance(data, dict) and "results" in data else data,
                     "note": wht_service.DEFAULT_SCHEDULE_SOURCE}
        return resp

    def perform_create(self, serializer):
        org = self._get_organisation()
        obj = serializer.save(organisation=org)
        _audit(self.request, org, "WHTScheduleRate", obj, "CREATE",
               {"rate": {"old": None, "new": f"{obj.payment_type}: company {obj.company_rate}%, individual "
                                              f"{obj.individual_rate}% from {obj.effective_from}"}})

    def perform_update(self, serializer):
        org = self._get_organisation()
        old = serializer.instance
        before = {f: str(getattr(old, f)) for f in ("company_rate", "individual_rate", "effective_from", "is_active", "label")}
        obj = serializer.save()
        changes = {f: {"old": before[f], "new": str(getattr(obj, f))} for f in before if before[f] != str(getattr(obj, f))}
        _audit(self.request, org, "WHTScheduleRate", obj, "UPDATE", changes)

    def perform_destroy(self, instance):
        org = self._get_organisation()
        _audit(self.request, org, "WHTScheduleRate", instance, "DELETE",
               {"rate": {"old": f"{instance.payment_type}: {instance.company_rate}/{instance.individual_rate}% "
                                f"from {instance.effective_from}", "new": None}})
        instance.delete()

    @action(detail=False, methods=["get"], url_path="payment-types")
    def payment_types(self, request):
        org = self._get_organisation()
        return Response({"results": [{"code": c, "label": l} for c, l in wht_service.payment_types(org)]})


class WHTSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = WHTSettings
        fields = ["small_vendor_threshold", "no_tin_multiplier", "remit_by_day"]

    def validate_remit_by_day(self, v):
        if v < 1 or v > 28:
            raise serializers.ValidationError("Choose a day from 1 to 28.")
        return v

    def validate_no_tin_multiplier(self, v):
        if v < 1 or v > 3:
            raise serializers.ValidationError("The multiplier is between 1 and 3.")
        return v

    def validate_small_vendor_threshold(self, v):
        if v < 0:
            raise serializers.ValidationError("The threshold cannot be negative.")
        return v


class WHTSettingsView(TenantFilterMixin, APIView):
    permission_classes = _PERMS

    def get(self, request):
        org = self._get_organisation()
        return Response(WHTSettingsSerializer(wht_service.get_settings(org)).data)

    def patch(self, request):
        org = self._get_organisation()
        inst = wht_service.get_settings(org)
        before = WHTSettingsSerializer(inst).data
        ser = WHTSettingsSerializer(inst, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        after = ser.data
        changes = {k: {"old": str(before[k]), "new": str(after[k])} for k in after if str(before[k]) != str(after[k])}
        if changes:
            _audit(request, org, "WHTSettings", inst, "UPDATE", changes)
        return Response(after)


class WHTDeductionSerializer(serializers.ModelSerializer):
    bill_number = serializers.CharField(source="bill.bill_number", read_only=True)
    remittance_reference = serializers.CharField(source="remittance.reference", read_only=True, default="")
    remitted_on = serializers.DateField(source="remittance.remitted_on", read_only=True, default=None)
    overdue = serializers.SerializerMethodField()

    class Meta:
        model = WHTDeduction
        fields = ["id", "bill", "bill_number", "supplier", "supplier_name", "supplier_tin", "payee_type",
                  "payment_type", "payment_type_label", "scheduled_rate_percent", "rate_percent", "rate_note",
                  "gross_paid", "base_amount", "wht_amount", "net_paid", "deduction_date", "due_date", "status",
                  "remittance", "remittance_reference", "remitted_on",
                  "certificate_issued_on", "certificate_number", "overdue"]
        read_only_fields = fields

    def get_overdue(self, obj):
        return obj.status == WHTDeduction.WITHHELD and obj.due_date < timezone.localdate()


class WHTRemittanceSerializer(serializers.ModelSerializer):
    deduction_count = serializers.SerializerMethodField()

    class Meta:
        model = WHTRemittance
        fields = ["id", "remitted_on", "reference", "amount", "method", "notes", "deduction_count", "created_at"]
        read_only_fields = fields

    def get_deduction_count(self, obj):
        return obj.deductions.count()


class WHTDeductionViewSet(TenantFilterMixin, viewsets.ReadOnlyModelViewSet):
    idempotent_actions = ("remit",)

    serializer_class = WHTDeductionSerializer
    permission_classes = _PERMS
    queryset = WHTDeduction.objects.all()

    def get_queryset(self):
        org = self._get_organisation()
        qs = WHTDeduction.objects.filter(organisation=org).select_related("bill", "remittance")
        st = self.request.query_params.get("status")
        if st:
            qs = qs.filter(status=st)
        return qs

    @action(detail=False, methods=["get"])
    def summary(self, request):
        org = self._get_organisation()
        today = timezone.localdate()
        rows = list(WHTDeduction.objects.filter(organisation=org, status=WHTDeduction.WITHHELD))
        total = sum((Decimal(str(r.wht_amount)) for r in rows), Decimal("0"))
        overdue = [r for r in rows if r.due_date < today]
        return Response({
            "to_pay_over": str(total), "count": len(rows),
            "overdue_amount": str(sum((Decimal(str(r.wht_amount)) for r in overdue), Decimal("0"))),
            "overdue_count": len(overdue),
            "next_due_date": str(min((r.due_date for r in rows), default="")) or None,
            "certificates_outstanding": WHTDeduction.objects.filter(
                organisation=org, certificate_issued_on__isnull=True, wht_amount__gt=0).count(),
        })

    @action(detail=False, methods=["post"])
    def remit(self, request):
        """Body: {deduction_ids: [...], remitted_on, reference, method?, notes?}"""
        org = self._get_organisation()
        ids = request.data.get("deduction_ids") or []
        if not isinstance(ids, list) or not ids:
            return Response({"error": "Choose at least one deduction to pay over."}, status=400)
        try:
            remitted_on = _date.fromisoformat(str(request.data.get("remitted_on") or timezone.localdate()))
        except ValueError:
            return Response({"error": "remitted_on must be YYYY-MM-DD."}, status=400)
        method = request.data.get("method") or "bank_transfer"
        if method not in ("bank_transfer", "cash"):
            return Response({"error": "method must be bank_transfer or cash."}, status=400)
        try:
            rem = wht_service.remit(org, ids, remitted_on, request.data.get("reference", ""), request.user,
                                    method=method, notes=request.data.get("notes", ""))
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)
        except Exception as exc:       # period locked, account not set up, bad id format
            from apps.accounting.exceptions import GLAccountNotConfigured
            if isinstance(exc, GLAccountNotConfigured):
                return Response({"error": "The ledger has no account for %s yet." % exc.role}, status=400)
            if exc.__class__.__name__ in ("PeriodLockedError", "ValidationError"):
                return Response({"error": str(exc)}, status=400)
            raise
        _audit(request, org, "WHTRemittance", rem, "CREATE",
               {"amount": {"old": None, "new": str(rem.amount)}, "reference": {"old": None, "new": rem.reference}})
        return Response(WHTRemittanceSerializer(rem).data, status=201)

    @action(detail=True, methods=["post"])
    def certificate(self, request, pk=None):
        """Body: {certificate_number, issued_on?}: the WHT credit note was given to the supplier."""
        ded = self.get_object()
        number = (request.data.get("certificate_number") or "").strip()
        if not number:
            return Response({"error": "Enter the credit note number."}, status=400)
        try:
            issued = _date.fromisoformat(str(request.data.get("issued_on") or timezone.localdate()))
        except ValueError:
            return Response({"error": "issued_on must be YYYY-MM-DD."}, status=400)
        ded.certificate_number = number[:100]
        ded.certificate_issued_on = issued
        ded.save(update_fields=["certificate_number", "certificate_issued_on", "updated_at"])
        _audit(request, self._get_organisation(), "WHTDeduction", ded, "UPDATE",
               {"certificate_number": {"old": "", "new": number}})
        return Response(WHTDeductionSerializer(ded).data)


class WHTRemittanceViewSet(TenantFilterMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = WHTRemittanceSerializer
    permission_classes = _PERMS
    queryset = WHTRemittance.objects.all()

    def get_queryset(self):
        return WHTRemittance.objects.filter(organisation=self._get_organisation())
