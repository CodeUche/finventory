"""F13, step 2 of 2: the database allows only one open store-credit cash-out request per customer.
Additive: old code never creates two, so it keeps working while this is applied."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0029_refund_cash_out_tidy_duplicates")]
    operations = [
        migrations.AddConstraint(
            model_name="refundrequest",
            constraint=models.UniqueConstraint(
                fields=("customer",),
                condition=models.Q(kind="credit_cash_out", status="pending", customer__isnull=False, is_deleted=False),
                name="uniq_open_cash_out_per_customer",
            ),
        ),
    ]
