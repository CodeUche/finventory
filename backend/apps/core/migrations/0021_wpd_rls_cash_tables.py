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
        ("inventory", "0019_wpd_casualty_reasons"),
    ]

    operations = [
        # inventory 0019 adds columns to stockmovement. SQLite (the test database) rebuilds the whole table
        # for that and forgets the index core 0017 made on it; on PostgreSQL this is a harmless no-op.
        migrations.RunSQL(
            sql="CREATE INDEX IF NOT EXISTS inventory_stockmovement_org_created_idx "
                "ON inventory_stockmovement (organisation_id, created_at DESC);",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunPython(apply_rls(TABLES, LABEL), revert_rls(TABLES, LABEL), atomic=False),
    ]
