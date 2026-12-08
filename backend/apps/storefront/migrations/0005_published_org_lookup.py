"""
The one lookup a public shop request needs before it has a tenant.

storefront_storefront is under row-level security (core 0014), and the API
connects as the restricted ``audity_app`` role. A public request arrives with no
tenant, so it could not even find the shop that names its tenant: every public
shop page answered "This shop is not available."

This adds a SECURITY DEFINER function that turns a PUBLISHED slug into its
organisation id and returns nothing else. It runs as its owner (the migration
role, which owns the table, so the policy does not apply inside it). The caller
then sets app.current_org_id and every later query is bound by the unchanged
policies.

Additive: no table, column, policy or data changes. Old application code ignores
the function, so it is safe in a rolling deploy.
"""

from django.db import migrations

FUNCTION = "public.storefront_published_org_id(text)"

CREATE_SQL = f"""
CREATE OR REPLACE FUNCTION public.storefront_published_org_id(p_slug text)
RETURNS uuid
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT organisation_id
      FROM public.storefront_storefront
     WHERE slug = p_slug AND is_published
$$;

REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'audity_app') THEN
        GRANT EXECUTE ON FUNCTION {FUNCTION} TO audity_app;
    END IF;
END
$$;
"""


def create(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return  # SQLite has no row-level security; the service queries the table directly.
    # params=None: send the SQL as written, with no %-placeholder processing.
    schema_editor.execute(CREATE_SQL, params=None)


def drop(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"DROP FUNCTION IF EXISTS {FUNCTION}")


class Migration(migrations.Migration):
    dependencies = [("storefront", "0004_wpc_delivery_vat")]

    operations = [migrations.RunPython(create, drop)]
