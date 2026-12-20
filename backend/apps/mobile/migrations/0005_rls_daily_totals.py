"""
Row-level security on mobile_mobiledailytotal, the only phone table that carries an organisation.

Same policy as every other tenant table (apps/core/rls_policy.py, core 0016): rows are visible and
writable only when organisation_id equals app.current_org_id. The other phone tables (sessions,
refresh passes, deletion requests and codes) belong to a PERSON and have no organisation column, so
there is nothing to match a business policy against; they are covered by the person-level checks in
the phone gate instead.

Grants: new tables get their rights for audity_app from the default privileges that
`manage.py setup_rls_role` sets once. If the role already exists we also grant here, so the table
works even on a database where those defaults were never set (the same "only if the role exists"
rule the pre-tenant lookup migrations use).
"""

from django.db import migrations

from apps.core.rls_policy import apply_rls, revert_rls

TABLES = ["mobile_mobiledailytotal"]
LABEL = "mobile.0005"


def grant_to_app_role(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'audity_app'")
        if cursor.fetchone():
            for table in TABLES:
                cursor.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO audity_app')


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("mobile", "0004_account_deletion_codes"),
    ]

    operations = [
        migrations.RunPython(apply_rls(TABLES, LABEL), revert_rls(TABLES, LABEL), atomic=False),
        migrations.RunPython(grant_to_app_role, migrations.RunPython.noop, atomic=False),
    ]
