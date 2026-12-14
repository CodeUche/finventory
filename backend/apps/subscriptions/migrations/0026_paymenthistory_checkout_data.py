from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive only: two columns with a database default of "", so code that
    does not know them can still insert. No data migration, no downtime."""

    dependencies = [
        ("subscriptions", "0025_plan_max_connectors"),
    ]

    operations = [
        migrations.AddField(
            model_name="paymenthistory",
            name="checkout_access_code",
            field=models.CharField(blank=True, default="", db_default="", max_length=100),
        ),
        migrations.AddField(
            model_name="paymenthistory",
            name="checkout_url",
            field=models.CharField(blank=True, default="", db_default="", max_length=500),
        ),
    ]
