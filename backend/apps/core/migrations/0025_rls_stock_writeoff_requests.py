"""
Row-level security for the one tenant table the casualty-approval work added:
inventory_stockwriteoffrequest (inventory 0020). Same policy shape as 0024; see apps/core/rls_policy.py.
"""

from django.db import migrations

from apps.core.rls_policy import apply_rls, revert_rls

TABLES = ["inventory_stockwriteoffrequest"]

LABEL = "core.0025 (stock write-off requests)"


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0024_wpa_rls_customer_money"),
        ("inventory", "0020_writeoff_requests_and_org_folder"),
    ]

    operations = [
        migrations.RunPython(apply_rls(TABLES, LABEL), revert_rls(TABLES, LABEL), atomic=False),
    ]
