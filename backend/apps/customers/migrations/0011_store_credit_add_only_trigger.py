"""F5: the store-credit ledger is add-only in the database too (no UPDATE, no DELETE).
Additive and safe to deploy while the old code runs: the old code never changes these rows."""
from django.db import migrations

from apps.core.append_only import add_only_trigger


class Migration(migrations.Migration):
    dependencies = [("customers", "0010_wpa_customer_money")]
    operations = [add_only_trigger(
        "customers_storecreditmovement", ["bank_account_id", "invoice_id", "recorded_by_id", "till_session_id"])]
