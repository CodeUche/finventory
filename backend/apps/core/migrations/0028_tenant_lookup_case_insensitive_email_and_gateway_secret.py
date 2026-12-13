"""
Two small changes to ``public.app_tenant_lookup`` (same shape as 0026, still returns only ids):

  * ``invitation_email`` now matches case-insensitively, so an invitation sent to
    "Ada@Shop.com" is found by a user who signed up as "ada@shop.com".
  * new kind ``gateway_secret``: which businesses already use this payment-gateway secret
    (as secret key or webhook secret). Used to refuse the same secret on two businesses.

Replaces the function only: no table or data change, safe in a rolling deploy.
"""
import importlib

from django.db import migrations

_base = importlib.import_module("apps.core.migrations.0026_tenant_lookup_function")

_OLD_EMAIL = "WHERE email = p_key AND NOT is_consumed"
_NEW_EMAIL = "WHERE lower(email) = lower(p_key) AND NOT is_consumed"
_OLD_PROVIDER = "    ELSIF p_kind = 'payment_reference' THEN"
_NEW_SECRET = """    ELSIF p_kind = 'gateway_secret' THEN
        RETURN QUERY SELECT DISTINCT organisation_id FROM public.payments_paymentgatewayconfig
                      WHERE secret_key = p_key OR webhook_secret = p_key;
    ELSIF p_kind = 'payment_reference' THEN"""

NEW_SQL = (_base.CREATE_SQL
           .replace(_OLD_EMAIL, _NEW_EMAIL)
           .replace(_OLD_PROVIDER, _NEW_SECRET, 1))
assert _NEW_EMAIL in NEW_SQL and "gateway_secret" in NEW_SQL


def forwards(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(NEW_SQL, params=None)


def backwards(apps, schema_editor):
    _base.create(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("core", "0027_partner_lookup_function")]
    operations = [migrations.RunPython(forwards, backwards)]
