"""
Add the 0.4.3 foundation accounts and mapping roles to existing organisations.

    # What would happen, for every organisation (default: writes nothing)
    python manage.py ensure_foundation_accounts

    # One organisation
    python manage.py ensure_foundation_accounts --org <uuid>

    # Do it
    python manage.py ensure_foundation_accounts --apply

Additive and idempotent: creates only what is missing (get-or-create by
organisation + code, next free code if the proposed one is taken), maps a role
only where it is still empty, never renames or renumbers anything and never
overwrites an organisation's own mapping. Safe to run twice.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "Create missing foundation GL accounts and map their roles. Dry-run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--org", help="Only this organisation (uuid).")
        parser.add_argument("--apply", action="store_true", help="Make the changes. Without this nothing is written.")

    def handle(self, *args, **opts):
        from apps.accounting.foundation_accounts import ensure_foundation_accounts
        from apps.core.tenant_context import organisation_context
        from apps.tenancy.models import Organisation

        orgs = Organisation.objects.all()
        if opts["org"]:
            orgs = orgs.filter(id=opts["org"])
            if not orgs.exists():
                raise CommandError("No such organisation.")
        apply_ = opts["apply"]
        self.stdout.write("APPLYING CHANGES." if apply_ else "DRY RUN: nothing will be written. Add --apply to make the changes.")
        total = {"created": 0, "adopted": 0, "mapped": 0, "kept": 0}
        failed = 0
        for org in orgs:
            try:
                with organisation_context(org.id):
                    with transaction.atomic():
                        report = ensure_foundation_accounts(org)
                        if not apply_:
                            transaction.set_rollback(True)  # show the result, keep nothing
            except Exception as exc:  # noqa: BLE001
                failed += 1
                self.stderr.write(f"[{org.name}] FAILED: {exc}")
                continue
            for k in total:
                total[k] += len(report[k])
            created = ", ".join(f"{c} ({r})" for r, c in report["created"]) or "none"
            self.stdout.write(f"[{org.name}] created: {created}; mapped: {len(report['mapped'])}; "
                              f"own mapping kept: {len(report['kept'])}")
        verb = "done" if apply_ else "would be done"
        self.stdout.write(f"Finished. Accounts created: {total['created']}, existing accounts adopted: {total['adopted']}, "
                          f"roles mapped: {total['mapped']}, roles left as the organisation set them: {total['kept']}, "
                          f"organisations failed: {failed}. ({verb})")
