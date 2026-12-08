"""
A payment event id is unique within one business, not across the platform.

The id comes from the body the merchant's key signs, so one business could use
up an id that another business's provider would send later, and that genuine
payment was then ignored as a replay.

Loosening only: the new constraint is added before the old one is dropped, no
existing rows can violate it, and code from the previous release keeps working.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("payments", "0004_wpd_gateway_settlement")]

    operations = [
        migrations.AddConstraint(
            model_name="paymenteventlog",
            constraint=models.UniqueConstraint(
                fields=["organisation", "provider", "event_id"], name="unique_payment_event_per_org",
            ),
        ),
        migrations.RemoveConstraint(model_name="paymenteventlog", name="unique_payment_event"),
    ]
