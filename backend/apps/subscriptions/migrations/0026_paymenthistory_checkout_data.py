from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive only: two blank-default columns, no data migration, no downtime."""

    dependencies = [
        ("subscriptions", "0025_plan_max_connectors"),
    ]

    operations = [
        migrations.AddField(
            model_name="paymenthistory",
            name="checkout_access_code",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="paymenthistory",
            name="checkout_url",
            field=models.CharField(blank=True, default="", max_length=500),
        ),
    ]
