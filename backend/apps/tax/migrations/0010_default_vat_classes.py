"""
Give every existing Nigerian business the Standard, Zero-rated and Exempt VAT classes it
is missing. Additive only: a business's own classes are never changed.

``tax_taxclass`` is under row-level security, so each business is handled inside
its own organisation context. Safe to run again. Reversing does nothing: by then
products may point at these classes.
"""
from django.db import migrations


def seed(apps, schema_editor):
    from apps.core.tenant_context import organisation_context
    from apps.tax.defaults import add_missing_vat_classes

    Organisation = apps.get_model("tenancy", "Organisation")
    TaxClass = apps.get_model("tax", "TaxClass")
    db = schema_editor.connection.alias
    nigerian = Organisation._base_manager.using(db).filter(country="NG")
    for org_id in list(nigerian.values_list("id", flat=True)):
        with organisation_context(org_id):
            add_missing_vat_classes(TaxClass, org_id)


class Migration(migrations.Migration):

    dependencies = [
        ("tax", "0009_wpb_wht_schedule_and_deductions"),
        ("tenancy", "0040_organisation_input_vat_share_percent"),
        ("core", "0027_partner_lookup_function"),
    ]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
