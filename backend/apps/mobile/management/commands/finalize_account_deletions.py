from django.core.management.base import BaseCommand

from apps.mobile.account import finalize_due_deletions


class Command(BaseCommand):
    help = "Anonymise people whose 30-day account deletion wait is over (business records are kept)."

    def handle(self, *args, **options):
        self.stdout.write(f"Anonymised {finalize_due_deletions()} accounts.")
