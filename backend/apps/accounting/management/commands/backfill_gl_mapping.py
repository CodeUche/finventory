"""
Complete the GL account mapping of businesses that strict GL mode would refuse.

    python manage.py backfill_gl_mapping              # dry run, writes nothing
    python manage.py backfill_gl_mapping --apply
    python manage.py backfill_gl_mapping --org <uuid> --apply

Only a mapping nobody has worked on (none, or no role set) is filled, and only
with the standard chart's own accounts (see
AccountMappingService.complete_from_seeded_chart). A business with no accounts at
all gets the standard chart first. Whatever is still missing is listed for the
business to choose itself.

Run it with the database owner role (the one migrations use): the restricted
application role cannot list businesses.
"""

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Fill missing GL mappings from the standard chart. Dry-run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--org", help="Only this organisation (uuid).")
        parser.add_argument("--apply", action="store_true", help="Make the changes.")

    def handle(self, *args, **opts):
        from apps.accounting.models import Account, AccountMapping
        from apps.accounting.services import (
            AccountingService, AccountMappingService, missing_strict_gl_roles,
        )
        from apps.core.tenant_context import organisation_context
        from apps.tenancy.models import Organisation

        orgs = Organisation.objects.filter(is_deleted=False, strict_gl_mode=True)
        if opts["org"]:
            orgs = orgs.filter(id=opts["org"])
        apply_ = opts["apply"]
        self.stdout.write("APPLYING CHANGES." if apply_ else "DRY RUN: nothing will be written.")
        affected = fixed = failed = 0
        for org in orgs:
            try:
                with organisation_context(org.id), transaction.atomic():
                    before = missing_strict_gl_roles(
                        AccountMapping.objects.filter(organisation=org).first())
                    if not before:
                        continue
                    affected += 1
                    if not Account.objects.filter(organisation=org).exists():
                        AccountingService.seed_chart_of_accounts(org)
                    after = missing_strict_gl_roles(
                        AccountMappingService.complete_from_seeded_chart(org))
                    if not after:
                        fixed += 1
                    self.stdout.write(f"[{org.id}] missing {len(before)}, still missing: "
                                      f"{', '.join(after) or 'none'}")
                    if not apply_:
                        transaction.set_rollback(True)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                self.stderr.write(f"[{org.id}] FAILED: {exc}")
        verb = "fixed" if apply_ else "would be fixed"
        self.stdout.write(f"Affected: {affected}. Fully {verb}: {fixed}. Failed: {failed}.")
