"""
Partner annual plans.

Each partner tier gets a yearly twin, priced at 12 x the monthly price (no
discount, by the founder's decision):

    partner-starter-annual   360,000  (monthly 30,000)
    partner-pro-annual       900,000  (monthly 75,000)
    partner-agency-annual  1,800,000  (monthly 150,000)

Features and limits are copied from the monthly plan as it is now (so later
edits to the monthly features, such as the connector quota, carry over). The
migration only adds rows: no schema change, nothing existing is edited, and it
is safe to run twice or on a database that already has these rows. Old code
running during a rolling deploy simply never lists or sells the new plans.

Reverse: a plan nobody has bought or subscribed to is deleted; one that is in
use is taken off sale instead, so history is never broken.
"""
from django.db import migrations

# monthly slug -> (annual slug, annual name, annual price, display_order)
ANNUAL = {
    "partner-starter": ("partner-starter-annual", "Partner Starter Annual", 360000, 10),
    "partner-pro": ("partner-pro-annual", "Partner Pro Annual", 900000, 11),
    "partner-agency": ("partner-agency-annual", "Partner Agency Annual", 1800000, 12),
}


def apply(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    for monthly_slug, (slug, name, price, order) in ANNUAL.items():
        monthly = Plan.objects.filter(slug=monthly_slug).first()
        if monthly is None:
            continue  # nothing to mirror (fresh databases create it in 0011)
        if Plan.objects.filter(slug=slug).exists() or Plan.objects.filter(name=name).exists():
            continue  # idempotent: never touch an existing row
        Plan.objects.create(
            name=name,
            slug=slug,
            description=f"{monthly.description} Billed once a year at 12 times the monthly price.",
            price=price,
            interval="annual",
            trial_days=0,
            is_active=True,
            is_public=True,
            display_order=order,
            features=dict(monthly.features or {}),
        )


def reverse_migration(apps, schema_editor):
    Plan = apps.get_model("subscriptions", "Plan")
    Subscription = apps.get_model("subscriptions", "Subscription")
    for slug, _name, _price, _order in ANNUAL.values():
        plan = Plan.objects.filter(slug=slug).first()
        if plan is None:
            continue
        if Subscription.objects.filter(plan=plan).exists():
            Plan.objects.filter(pk=plan.pk).update(is_active=False, is_public=False)
        else:
            plan.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("subscriptions", "0026_paymenthistory_checkout_data"),
    ]

    operations = [
        migrations.RunPython(apply, reverse_migration),
    ]
