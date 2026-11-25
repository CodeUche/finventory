"""
Row-level security for the tables work package D (cash handling) adds:
withholding records, bank deposits, gateway settlements and the daily control
check results. Same policy shape as migrations 0013 and 0020 (see
apps/core/rls_policy.py).
"""

from django.db import migrations

from apps.core.rls_policy import apply_rls, revert_rls

TABLES = [
    "sales_salewithholding",
    "sales_bankdeposit",
    "payments_gatewaysettlement",
    "payments_gatewaysettlementitem",
    "accounting_controlcheckrun",
]

LABEL = "core.0021 (WP-D)"


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0020_rls_r8_inventory_review_tables"),
        ("accounting", "0027_wpd_control_checks"),
        ("sales", "0025_wpd_cash_handling"),
        ("payments", "0004_wpd_gateway_settlement"),
    ]

    operations = [
        migrations.RunPython(apply_rls(TABLES, LABEL), revert_rls(TABLES, LABEL), atomic=False),
    ]
