"""
Which client businesses does this partner have rows in?

Partner links and access requests are locked to the CLIENT business, so the
partner's own cross-business screens saw nothing under ``audity_app``.

``app_partner_lookup(kind, key)`` is SECURITY DEFINER and returns organisation
ids and NOTHING else. The views only ever pass the signed-in user's own profile
id (or an invite token the user typed), then read under the unchanged policies,
one client at a time.

Additive: no table, policy or data changes, so it is safe in a rolling deploy.
"""

from django.db import migrations

FUNCTION = "public.app_partner_lookup(text, text)"

CREATE_SQL = """
CREATE OR REPLACE FUNCTION public.app_partner_lookup(p_kind text, p_key text)
RETURNS SETOF uuid
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF p_key IS NULL OR p_key = '' THEN
        RETURN;
    END IF;

    IF p_kind = 'partner_links' THEN
        RETURN QUERY SELECT DISTINCT organisation_id FROM public.tenancy_partnerclientlink
                      WHERE partner_id::text = p_key;
    ELSIF p_kind = 'partner_requests' THEN
        RETURN QUERY SELECT DISTINCT organisation_id FROM public.tenancy_partneraccessrequest
                      WHERE partner_id::text = p_key;
    ELSIF p_kind = 'partner_invite_token' THEN
        RETURN QUERY SELECT organisation_id FROM public.tenancy_partneraccessrequest
                      WHERE invite_token::text = lower(p_key);
    END IF;
END
$$;
"""


def create(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(CREATE_SQL, params=None)
    schema_editor.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC", params=None)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'audity_app'")
        if cursor.fetchone():
            cursor.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO audity_app")


def drop(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"DROP FUNCTION IF EXISTS {FUNCTION}", params=None)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0026_tenant_lookup_function"),
        ("tenancy", "0035_partneraccessrequest_scope_alter_invitation_role_and_more"),
    ]

    operations = [migrations.RunPython(create, drop)]
