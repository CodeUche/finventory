"""
Backfill the 0.4.3 foundation accounts (WHT Receivable, Customer Refunds
Payable, GRNI, Undeposited Funds, Gateway Clearing, Payment Gateway Fees,
Delivery Income, Casualty and Other Losses, Income Tax Payable, plus mapping of
WHT Payable and Opening Balance Equity) for every existing organisation.

Additive only: never renames or renumbers an account, never overwrites a
mapping that is already set. Idempotent: running it again changes nothing.

Safety design:
  * Each organisation is processed alone, inside its own tenant context (row
    level security) and its own savepoint. One organisation failing is logged
    and skipped; it can never fail the deploy.
  * It calls the live service (apps.accounting.foundation_accounts) so the list
    of accounts lives in one place. If a later schema change ever makes that
    unsafe on an old database, the skipped organisations are picked up by:
        python manage.py ensure_foundation_accounts
  * Reverse is a no-op: the accounts may already carry postings, and removing
    them would be destructive.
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
        logger.exception("0026 foundation accounts: could not list organisations; run ensure_foundation_accounts")
        return
    for org in orgs:
        try:
            with organisation_context(org.id), transaction.atomic():
                ensure_foundation_accounts(org)
            done += 1
        except Exception:  # noqa: BLE001 - never fail the deploy over one organisation
            skipped += 1
            logger.exception("0026 foundation accounts skipped for organisation %s", org.id)
    logger.info("0026 foundation accounts: %d organisation(s) done, %d skipped", done, skipped)


def noop(apps, schema_editor):
    """Intentionally empty: see module docstring."""


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0025_foundation_mapping_roles'),
        ('tenancy', '0040_organisation_input_vat_share_percent'),
    ]

    operations = [
        migrations.RunPython(backfill, noop),
    ]
