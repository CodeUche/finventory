"""
WP-B (0.4.3): row-level security on the four tenant tables the purchases-and-tax work added.

WHTScheduleRate, WHTSettings, WHTRemittance and WHTDeduction inherit TenantAwareModel, so they
need the same tenant_isolation policy as every other tenant table (RlsCoverageTests derives the
expected set from the models). Policy shape and the FORCE decision: apps/core/rls_policy.py.
Purely additive; reversible.
"""

from django.db import migrations

from apps.core.rls_policy import apply_rls, revert_rls

TABLES = [
    "tax_whtschedulerate",
    "tax_whtsettings",
    "tax_whtremittance",
    "tax_whtdeduction",
]

LABEL = "core.0021 (WP-B)"


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0020_rls_r8_inventory_review_tables"),
        ("tax", "0009_wpb_wht_schedule_and_deductions"),
    ]

    operations = [
        migrations.RunPython(apply_rls(TABLES, LABEL), revert_rls(TABLES, LABEL), atomic=False),
    ]
