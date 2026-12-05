"""
Map Delivery Income (4090) as every organisation's delivery-charge account (0.4.3, delivery-VAT work package).

0026 created the Delivery Income account for every existing organisation but left the
shipping_income_account mapping empty on purpose, so delivery stayed bundled in plain revenue while
the sales tests were rewritten. That work is done: sales now post a delivery charge to this account.

Additive and idempotent, and it never overwrites a choice an organisation made:
  * an organisation whose shipping_income_account is EMPTY gets its Delivery Income account mapped
    (an account it already had, e.g. "Delivery Charges Income", is adopted rather than duplicated);
  * an organisation that mapped its own delivery account keeps it;
  * running it again changes nothing.

Existing postings are not touched: invoices raised before this keep the revenue lines they were posted with
(a void or an edit mirrors the entry that was actually posted).

Same safety design as 0026: each organisation alone, in its own tenant context and savepoint, one failing is
logged and skipped (never fails the deploy); the skipped ones are picked up by
    python manage.py ensure_foundation_accounts
Reverse is a no-op: the mapping may already have postings behind it.
"""

import logging

from django.db import migrations, transaction

logger = logging.getLogger(__name__)


def backfill(apps, schema_editor):
    from apps.core.tenant_context import organisation_context
    from apps.tenancy.models import Organisation
    from apps.accounting.foundation_accounts import ensure_foundation_accounts

    done = skipped = 0
    try:
        orgs = list(Organisation.objects.all())
    except Exception:  # noqa: BLE001 - never fail the deploy; the command can be run by hand
        logger.exception("0028 delivery income mapping: could not list organisations; run ensure_foundation_accounts")
        return
    for org in orgs:
        try:
            with organisation_context(org.id), transaction.atomic():
                ensure_foundation_accounts(org)
            done += 1
        except Exception:  # noqa: BLE001 - never fail the deploy over one organisation
            skipped += 1
            logger.exception("0028 delivery income mapping skipped for organisation %s", org.id)
    logger.info("0028 delivery income mapping: %d organisation(s) done, %d skipped", done, skipped)


def noop(apps, schema_editor):
    """Intentionally empty: see module docstring."""


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0027_wpd_control_checks'),
        ('tenancy', '0040_organisation_input_vat_share_percent'),
    ]

    operations = [
        migrations.RunPython(backfill, noop),
    ]
