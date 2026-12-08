"""
Which organisation does this belong to? The one question that has to be answered
before a request or job with no tenant can set one.

Provider webhooks, the Telegram bot, API keys, invitation links and several
background jobs arrive with only a reference, a token or an id. Under the
restricted ``audity_app`` role row-level security hid the very row that names the
tenant, so they all silently found nothing.

``app_tenant_lookup(kind, key)`` is SECURITY DEFINER and returns organisation ids
and NOTHING else: no secrets, no row contents. Each kind is a fixed query; there
is no dynamic SQL. The caller then sets app.current_org_id and does all its real
reading and checking (signatures, key hashes, expiry) under the unchanged
policies.

Additive: no table, policy or data changes, so it is safe in a rolling deploy.
"""

from django.db import migrations

FUNCTION = "public.app_tenant_lookup(text, text)"
UUID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

CREATE_SQL = f"""
CREATE OR REPLACE FUNCTION public.app_tenant_lookup(p_kind text, p_key text)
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

    IF p_kind = 'gateway_provider' THEN
        RETURN QUERY SELECT organisation_id FROM public.payments_paymentgatewayconfig
                      WHERE provider = p_key AND is_active;
    ELSIF p_kind = 'payment_reference' THEN
        RETURN QUERY SELECT organisation_id FROM public.subscriptions_paymenthistory
                      WHERE provider_payment_id = p_key;
    ELSIF p_kind = 'firs_submission' THEN
        RETURN QUERY SELECT organisation_id FROM public.einvoicing_firssubmission
                      WHERE submission_ref = p_key;
    ELSIF p_kind = 'telegram_code' THEN
        RETURN QUERY SELECT organisation_id FROM public.connectors_connectorconnection
                      WHERE connector_key = 'telegram' AND status = 'pending'
                        AND pending_session_token = p_key;
    ELSIF p_kind = 'api_key_prefix' THEN
        RETURN QUERY SELECT DISTINCT organisation_id FROM public.integrations_organisationapikey
                      WHERE key_prefix = p_key AND is_active;
    ELSIF p_kind = 'invitation_email' THEN
        RETURN QUERY SELECT DISTINCT organisation_id FROM public.tenancy_invitation
                      WHERE email = p_key AND NOT is_consumed AND NOT is_rejected
                        AND expires_at >= now();
    ELSIF p_key ~* '{UUID_RE}' THEN
        IF p_kind = 'invitation_token' THEN
            RETURN QUERY SELECT organisation_id FROM public.tenancy_invitation WHERE token = p_key::uuid;
        ELSIF p_kind = 'invoice' THEN
            RETURN QUERY SELECT organisation_id FROM public.sales_invoice WHERE id = p_key::uuid;
        ELSIF p_kind = 'sale_return' THEN
            RETURN QUERY SELECT organisation_id FROM public.sales_salereturn WHERE id = p_key::uuid;
        ELSIF p_kind = 'payroll_run' THEN
            RETURN QUERY SELECT organisation_id FROM public.payroll_payrollrun WHERE id = p_key::uuid;
        END IF;
    END IF;
END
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
        return
    schema_editor.execute(CREATE_SQL, params=None)


def drop(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"DROP FUNCTION IF EXISTS {FUNCTION}")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0025_rls_stock_writeoff_requests"),
        ("payments", "0004_wpd_gateway_settlement"),
        ("subscriptions", "0025_plan_max_connectors"),
        ("einvoicing", "0003_sandbox_testing"),
        ("connectors", "0003_alter_connectoraddonsubscription_connector_key_and_more"),
        ("integrations", "0003_alter_webhooksubscription_options"),
        ("tenancy", "0040_organisation_input_vat_share_percent"),
        ("sales", "0030_refund_one_open_cash_out_per_customer"),
        ("payroll", "0018_alter_employee_unique_together_and_more"),
    ]

    operations = [migrations.RunPython(create, drop)]
