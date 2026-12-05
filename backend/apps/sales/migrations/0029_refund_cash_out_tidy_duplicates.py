"""F13, step 1 of 2 (data): if any customer already has more than one OPEN store-credit cash-out request,
keep the newest and mark the older ones expired, so the unique rule in 0030 can be created.
Normally there are none: the code already refused a second one. Nothing here touches money."""
from django.db import migrations


def tidy(apps, schema_editor):
    RefundRequest = apps.get_model("sales", "RefundRequest")
    seen = set()
    rows = RefundRequest.objects.filter(
        kind="credit_cash_out", status="pending", customer__isnull=False, is_deleted=False,
    ).order_by("-requested_at")
    for r in rows.iterator():
        if r.customer_id in seen:
            r.status = "expired"
            r.decision_note = (r.decision_note + " Closed automatically: a newer cash-out was open.").strip()
            r.save(update_fields=["status", "decision_note"])
        else:
            seen.add(r.customer_id)


class Migration(migrations.Migration):
    dependencies = [("sales", "0028_refund_audit_add_only_trigger")]
    operations = [migrations.RunPython(tidy, migrations.RunPython.noop)]
