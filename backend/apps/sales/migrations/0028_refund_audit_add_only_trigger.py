"""F5: the refund audit trail is add-only in the database too (no UPDATE, no DELETE).
Additive and safe to deploy while the old code runs: the old code never changes these rows."""
from django.db import migrations

from apps.core.append_only import add_only_trigger


class Migration(migrations.Migration):
    dependencies = [("sales", "0027_wpc_delivery_vat")]
    operations = [add_only_trigger("sales_refundauditentry", ["request_id", "invoice_id", "actor_id"])]
