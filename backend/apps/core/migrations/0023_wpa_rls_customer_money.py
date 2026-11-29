"""
Row-level security for the four tenant tables the customer-money work added:
StoreCreditMovement (customers 0010) and RefundRequest, RefundPayout,
RefundAuditEntry (sales 0025). Same policy shape as R-8 (core 0020); see
apps/core/rls_policy.py. RlsCoverageTests derives the expected set from the models.
"""

from django.db import migrations

from apps.core.rls_policy import apply_rls, revert_rls

TABLES = [
    "customers_storecreditmovement",
    "sales_refundrequest",
    "sales_refundpayout",
    "sales_refundauditentry",
]

LABEL = "core.0023 (WP-A customer money)"


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0022_wpa_customer_money"),
        ("customers", "0010_wpa_customer_money"),
        ("sales", "0026_wpa_customer_money"),
    ]

    operations = [
        migrations.RunPython(apply_rls(TABLES, LABEL), revert_rls(TABLES, LABEL), atomic=False),
    ]
